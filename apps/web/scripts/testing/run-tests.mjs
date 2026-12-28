/**
 * Run Web unit tests, including feature subdirectories.
 *
 *   node scripts/testing/run-tests.mjs                               run all tests in parallel
 *   node scripts/testing/run-tests.mjs --list                        print discovered (or filtered) test files
 *   node scripts/testing/run-tests.mjs --test-concurrency=4          override worker count
 *   node scripts/testing/run-tests.mjs path/to/file.test.mjs         run specific test file(s)
 *   node scripts/testing/run-tests.mjs send-queue                    run tests whose path matches substring
 */
import { readdirSync } from 'node:fs';
import { availableParallelism } from 'node:os';
import { join, relative } from 'node:path';
import { fileURLToPath } from 'node:url';
import { spawnSync } from 'node:child_process';

const root = fileURLToPath(new URL('../../', import.meta.url));
const defaultConcurrency = Math.min(10, Math.max(1, availableParallelism() - 2));

function collect(directory) {
  return readdirSync(directory, { withFileTypes: true }).flatMap(entry => {
    const path = join(directory, entry.name);
    return entry.isDirectory() ? collect(path) : entry.isFile() && entry.name.endsWith('.test.mjs') ? [path] : [];
  });
}

const files = collect(join(root, 'tests')).sort();
if (!files.length) throw new Error('No Web tests discovered');

const relFiles = files.map(file => relative(root, file).replaceAll('\\', '/'));
const rawArgs = process.argv.slice(2);
let listOnly = false;
let concurrency = defaultConcurrency;
const extraFlags = [];
const patterns = [];

for (let i = 0; i < rawArgs.length; i += 1) {
  const arg = rawArgs[i];
  if (arg === '--list') {
    listOnly = true;
  } else if (arg.startsWith('--test-concurrency=')) {
    concurrency = arg.slice('--test-concurrency='.length);
  } else if (arg === '--test-concurrency' && i + 1 < rawArgs.length) {
    concurrency = rawArgs[i + 1];
    i += 1;
  } else if (arg.startsWith('--test-name-pattern=') || arg.startsWith('--test-only')) {
    extraFlags.push(arg);
  } else if (arg === '--test-name-pattern' && i + 1 < rawArgs.length) {
    extraFlags.push(arg, rawArgs[i + 1]);
    i += 1;
  } else if (!arg.startsWith('-')) {
    const normalized = arg.replaceAll('\\', '/').replace(/^\.\//, '').replace(/^apps\/web\//, '');
    patterns.push(normalized);
  } else {
    extraFlags.push(arg);
  }
}

let targets;
if (!patterns.length) {
  targets = null;
} else {
  const matched = new Set();
  const globs = [];
  for (const pattern of patterns) {
    if (/[*?]/.test(pattern)) {
      globs.push(pattern);
      continue;
    }
    const exact = relFiles.find(file => file === pattern);
    if (exact) {
      matched.add(exact);
      continue;
    }
    for (const file of relFiles) {
      if (file.includes(pattern)) matched.add(file);
    }
  }
  targets = [...[...matched].sort(), ...globs];
  if (!targets.length) {
    throw new Error(`No Web tests matched: ${patterns.join(', ')}`);
  }
}

if (listOnly) {
  const shown = targets ? targets : files;
  console.log(shown.join('\n'));
} else {
  // The spec reporter ends with the list of failing tests; node's default when
  // stdout is a pipe (TAP) buries each failure among 1400 "ok" lines.
  // A pattern, because the names of all files are longer than the 32,767
  // characters a command line may have on Windows.
  const testArgs = targets ?? ['tests/**/*.test.mjs'];
  const result = spawnSync(
    process.execPath,
    [
      '--no-warnings',
      '--experimental-strip-types',
      '--test',
      `--test-concurrency=${concurrency}`,
      '--test-reporter=spec',
      '--test-reporter-destination=stdout',
      ...extraFlags,
      ...testArgs,
    ],
    { cwd: root, stdio: 'inherit' },
  );
  if (result.error) throw result.error;
  process.exitCode = result.status ?? 1;
}
