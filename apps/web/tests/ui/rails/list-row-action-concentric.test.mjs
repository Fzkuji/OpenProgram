import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const web = dirname(fileURLToPath(new URL('../../../package.json', import.meta.url)));

function read(relPath) {
  return readFileSync(join(web, relPath), 'utf8');
}

test('controls.css defines proportional concentric list-row action tokens', () => {
  const controlsCss = read('app/styles/design/controls.css');
  assert.match(controlsCss, /--ui-list-action-inset:\s*4px;/);
  assert.match(
    controlsCss,
    /--ui-list-action-size:\s*min\(var\(--ui-button-h-xs\),\s*calc\(var\(--ui-list-h\)\s*-\s*2\s*\*\s*var\(--ui-list-action-inset\)\)\);/,
  );
  assert.match(
    controlsCss,
    /--ui-list-action-radius:\s*calc\(var\(--ui-list-radius\)\s*-\s*var\(--ui-list-action-inset\)\);/,
  );
});

test('list-row.css defines concentric action classes and focus/open title-fade rules', () => {
  const listRowCss = read('app/styles/base/list-row.css');
  assert.match(
    listRowCss,
    /\.ui-list-item-action\s*\{\s*border-radius:\s*var\(--ui-list-action-radius\);/,
  );
  assert.match(
    listRowCss,
    /\.ui-list-item-action-slot\s*\{\s*right:\s*calc\(var\(--ui-list-action-inset\)\s*-\s*1px\);/,
  );
  assert.match(
    listRowCss,
    /\.group:hover \.title-fade,\s*\.group\[data-key-focus\] \.title-fade,\s*\.group\[data-menu-open\] \.title-fade/,
  );
  // A :has() here costs every DOM change on the page a restyle; the rows
  // mark their open menu themselves.
  assert.doesNotMatch(listRowCss.replace(/\/\*[\s\S]*?\*\//g, ""), /:has\(/);
  assert.match(read('components/sidebar/sessions/conv-item.tsx'), /data-menu-open=\{menuOpen \? "" : undefined\}/);
  assert.match(read('components/sidebar/sessions/project-group-header.tsx'), /data-menu-open=\{menuOpen \? "" : undefined\}/);
});

test('sidebar row trailing actions use shared concentric classes and 22px action size', () => {
  const convItem = read('components/sidebar/sessions/conv-item.tsx');
  assert.match(convItem, /ui-list-item-action\s+ui-list-item-action-slot/);
  assert.match(convItem, /size-\(--ui-list-action-size\)/);
  assert.match(convItem, /focus-visible:opacity-100/);
  assert.doesNotMatch(convItem, /\bright-\[3px\]/);
  assert.doesNotMatch(convItem, /\brounded-sm\b/);
  assert.doesNotMatch(convItem, /size-\(--ui-button-h-xs\)/);

  const favoritesList = read('components/sidebar/sessions/favorites-list.tsx');
  // Its slot is measured from the label it stands in, not from the row (sidebar.module.css).
  assert.match(favoritesList, /styles\.programMenu, `ui-list-item-action /);
  assert.match(read('components/sidebar/sidebar.module.css'), /\.programMenu \{ right: calc\(var\(--ui-list-action-inset\) - 9px\); \}/);
  assert.match(favoritesList, /size-\(--ui-list-action-size\)/);
  assert.doesNotMatch(favoritesList, /\bright-\[3px\]/);
  assert.doesNotMatch(favoritesList, /\brounded-sm\b/);
  assert.doesNotMatch(favoritesList, /size-\(--ui-button-h-xs\)/);

  const projectHeader = read('components/sidebar/sessions/project-group-header.tsx');
  assert.match(projectHeader, /ui-list-item-action-slot/);
  assert.doesNotMatch(projectHeader, /\bright-\[4px\]/);

  const navClasses = read('components/sidebar/nav-classes.ts');
  assert.match(navClasses, /sidebarProjectActionClass[\s\S]*ui-list-item-action/);
  assert.match(navClasses, /sidebarProjectActionClass[\s\S]*size-\(--ui-list-action-size\)/);
  assert.doesNotMatch(navClasses, /sidebarProjectActionClass[\s\S]*rounded-sm/);
  assert.doesNotMatch(navClasses, /sidebarProjectActionClass[\s\S]*size-\(--ui-button-h-xs\)/);
  assert.match(navClasses, /SIDEBAR_ROW_ACTION_ICON\s*=\s*14;/);
});
