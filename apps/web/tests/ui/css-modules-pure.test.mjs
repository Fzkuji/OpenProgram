// The production build refuses a CSS module's rule with no class of the
// module's own in it; the development server draws it all the same.
import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import { createRequire } from 'node:module';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import postcss from 'postcss';

const localByDefault = createRequire(import.meta.url)('next/dist/compiled/postcss-modules-local-by-default');
const web = fileURLToPath(new URL('../../', import.meta.url));

test('every rule of a CSS module has a class of its own', () => {
  const files = ['app', 'components', 'lib'].flatMap((top) =>
    readdirSync(join(web, top), { recursive: true }).filter((file) => file.endsWith('.module.css')).map((file) => join(top, file)));
  assert.ok(files.length > 50, `${files.length} modules found`);
  const refused = files.flatMap((file) => {
    try { postcss([localByDefault({ mode: 'pure' })]).process(readFileSync(join(web, file), 'utf8'), { from: file }).css; return []; }
    catch (error) { return [`${file}:${error.line} ${error.reason}`]; }
  });
  assert.deepEqual(refused, []);
});
