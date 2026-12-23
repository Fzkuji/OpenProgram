/** Run every Web unit test, including feature subdirectories. */
import { readdirSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { spawnSync } from 'node:child_process';

const root = fileURLToPath(new URL('../../', import.meta.url));
function collect(directory) {
  return readdirSync(directory, { withFileTypes: true }).flatMap(entry => {
    const path = join(directory, entry.name);
    return entry.isDirectory() ? collect(path) : entry.isFile() && entry.name.endsWith('.test.mjs') ? [path] : [];
  });
}
const files = collect(join(root, 'tests')).sort();
if (!files.length) throw new Error('No Web tests discovered');
if (process.argv.includes('--list')) {
  console.log(files.join('\n'));
} else {
  // The spec reporter ends with the list of failing tests; node's default when
  // stdout is a pipe (TAP) buries each failure among 1400 "ok" lines.
  // A pattern, because the names of all files are longer than the 32,767
  // characters a command line may have on Windows.
  const result = spawnSync(
    process.execPath,
    ['--no-warnings', '--experimental-strip-types', '--test', '--test-reporter=spec', '--test-reporter-destination=stdout', 'tests/**/*.test.mjs'],
    { cwd: root, stdio: 'inherit' },
  );
  if (result.error) throw result.error;
  process.exitCode = result.status ?? 1;
}
