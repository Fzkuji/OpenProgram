/**
 * Run desktop check scripts in parallel, matching apps/web/scripts/testing/run-checks.mjs style.
 *
 * Each named `check:*` script in `package.json` runs its own subcommands in order
 * (preserving any `&&` dependency within a group), while all groups run in parallel
 * across CPU cores without `npm run` startup overhead.
 *
 *   node scripts/run-checks.js check:packaged-files check:texts ...
 *   node scripts/run-checks.js --list [filters...]
 *   node scripts/run-checks.js windows webtabs
 */
'use strict';

const { readFileSync } = require('node:fs');
const { availableParallelism } = require('node:os');
const { join, resolve } = require('node:path');
const { spawn } = require('node:child_process');

const root = resolve(__dirname, '..');
const pkg = JSON.parse(readFileSync(join(root, 'package.json'), 'utf8'));
const STDERR_LINES = 20;

const allChecks = Object.keys(pkg.scripts).filter(name => name.startsWith('check:'));
const args = process.argv.slice(2);
const listOnly = args.includes('--list');
const selectors = args.filter(arg => !arg.startsWith('--'));

let selected;
if (!selectors.length) {
  selected = allChecks;
} else {
  const chosen = new Set();
  for (const selector of selectors) {
    if (pkg.scripts[selector] && selector.startsWith('check:')) {
      chosen.add(selector);
      continue;
    }
    const matches = allChecks.filter(name => name.includes(selector));
    if (!matches.length) {
      throw new Error(`No desktop check matched: ${selector}`);
    }
    for (const name of matches) chosen.add(name);
  }
  selected = [...chosen];
}

if (!selected.length) throw new Error('No desktop checks selected');

function splitCommands(command) {
  return command.split(/\s*&&\s*/).map(part => part.trim()).filter(Boolean);
}

function runCommand(command) {
  return new Promise(resolveRun => {
    const parts = command.split(/\s+/);
    const executable = parts[0] === 'node' ? process.execPath : parts[0];
    const cmdArgs = parts.slice(1);
    const child = spawn(executable, cmdArgs, {
      cwd: root,
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    let stdout = '';
    let stderr = '';
    child.stdout.on('data', chunk => { stdout += chunk; });
    child.stderr.on('data', chunk => { stderr += chunk; });
    child.on('error', error => {
      resolveRun({ code: 1, signal: null, stdout, stderr: `${stderr}${error.stack ?? error}` });
    });
    child.on('close', (code, signal) => {
      resolveRun({ code: code ?? 1, signal, stdout, stderr });
    });
  });
}

async function runCheckGroup(name) {
  const started = Date.now();
  const commands = splitCommands(pkg.scripts[name]);
  let stdout = '';
  let stderr = '';
  for (const command of commands) {
    const res = await runCommand(command);
    if (res.stdout) stdout += (stdout ? '\n' : '') + res.stdout;
    if (res.stderr) stderr += (stderr ? '\n' : '') + res.stderr;
    if (res.code !== 0) {
      return { name, command, code: res.code, signal: res.signal, stdout, stderr, ms: Date.now() - started };
    }
  }
  return { name, command: '', code: 0, signal: null, stdout, stderr, ms: Date.now() - started };
}

function excerpt({ stderr, stdout }) {
  const lines = (stderr.trim() || stdout.trim()).split('\n');
  const start = lines.findIndex(line => /^\w*Error\b|^Error \[|^AssertionError|not ok\b/.test(line));
  const body = start >= 0 ? lines.slice(start) : lines;
  const shown = body.slice(0, STDERR_LINES);
  if (body.length > shown.length) shown.push(`  ... (${body.length - shown.length} more lines)`);
  return shown;
}

if (listOnly) {
  console.log(selected.join('\n'));
} else {
  const concurrency = Math.min(selected.length, Math.max(1, availableParallelism() - 1));
  const results = new Array(selected.length);
  let next = 0;

  const workers = Array.from({ length: concurrency }, async () => {
    while (next < selected.length) {
      const index = next++;
      const result = await runCheckGroup(selected[index]);
      results[index] = result;
      const mark = result.code === 0 ? 'ok  ' : 'FAIL';
      console.log(`${mark} ${result.name} (${result.ms} ms)`);
    }
  });

  Promise.all(workers).then(() => {
    const failures = results.filter(result => result.code !== 0);
    if (failures.length) {
      console.log('');
      for (const failure of failures) {
        const why = failure.signal ? `killed by ${failure.signal}` : `exit ${failure.code}`;
        console.log(`--- ${failure.name} [${failure.command}] (${why})`);
        for (const line of excerpt(failure)) console.log(line);
        console.log('');
      }
      console.log(`${failures.length} of ${results.length} checks failed:`);
      for (const failure of failures) console.log(`  ${failure.name}`);
      process.exitCode = 1;
    } else {
      console.log(`\nAll ${results.length} desktop checks passed.`);
    }
  });
}
