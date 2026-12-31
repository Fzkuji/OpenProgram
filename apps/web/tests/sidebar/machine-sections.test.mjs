import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { chatKeeper, machineSections, projectKeeper } from '../../lib/projects/machine-sections.ts';

const read = (path) => readFileSync(new URL(`../../${path}`, import.meta.url), 'utf8');
const ids = (sections) => sections.map(({ machine, members }) => [machine, members.map((p) => p.id)]);

test('with every project on this computer the list has no computer level', () => {
  assert.equal(machineSections([{ id: 'a' }, { id: 'b', machine_id: 'local' }, { id: 'home', is_default: true, machine_id: 'omen' }], ['local', 'omen']), null);
  assert.equal(machineSections([], ['local']), null);
});

test('projects stand under their computer: this one first, the others in Settings order', () => {
  const projects = [
    { id: 'r2', machine_id: 'studio' }, { id: 'l1' }, { id: 'r1', machine_id: 'omen' },
    { id: 'l2', machine_id: '' }, { id: 'r3', machine_id: 'omen' },
  ];
  assert.deepEqual(ids(machineSections(projects, ['local', 'omen', 'studio'])), [
    ['local', ['l1', 'l2']], ['omen', ['r1', 'r3']], ['studio', ['r2']],
  ]);
});

test('with no project on this computer there is no section for it', () => {
  assert.deepEqual(ids(machineSections([{ id: 'r', machine_id: 'omen' }], ['local', 'omen'])), [['omen', ['r']]]);
});

test('a computer that is no longer configured comes last, where it first appears', () => {
  const projects = [{ id: 'x', machine_id: 'gone-b' }, { id: 'y', machine_id: 'gone-a' }, { id: 'z', machine_id: 'omen' }];
  assert.deepEqual(ids(machineSections(projects, ['local', 'omen'])), [['omen', ['z']], ['gone-b', ['x']], ['gone-a', ['y']]]);
});

test('a computer Settings does not list has the name its projects carry', () => {
  const [here, peer] = machineSections([{ id: 'a' }, { id: 'p', machine_id: 'node-9' }, { id: 'q', machine_id: 'node-9', machine_name: 'Linux Rig' }], ['local']);
  assert.equal(here.name, undefined);
  assert.equal(peer.name, 'Linux Rig');
});

test('a project is kept by the OpenProgram its id names; one on an SSH host is kept here', () => {
  assert.equal(projectKeeper('@node-9/p1'), 'node-9');
  assert.equal(projectKeeper('p1'), '');
  assert.equal(projectKeeper(''), '');
  const projects = [{ id: 'p1' }, { id: '@node-9/p1' }];
  assert.equal(chatKeeper('@node-9/p1', 'node-9', projects), 'node-9');
  assert.equal(chatKeeper(undefined, 'node-9', projects), 'node-9', 'a chat whose row names no project');
  assert.equal(chatKeeper(undefined, 'ssh-host', projects), '');
  assert.equal(chatKeeper('p1', 'ssh-host', projects), '');
  const row = read('components/sidebar/sessions/session-row.tsx');
  assert.match(row, /id !== home && projectKeeper\(id\) === keeper/);
});

test('a project under its computer names none; a chat row names one only outside project mode', () => {
  const list = read('components/sidebar/sessions/sessions-list.tsx');
  assert.match(list, /machineSections\(members, machineOrder\.split/);
  assert.match(list, /<MachineSectionHeader\s+machineId=\{machine\}\s+count=\{countOf\(each\)\}/);
  assert.match(list, /projectItem\(project, !!machine\)/);
  assert.match(list, /rowMachines: !projectMode/);
  const group = read('components/sidebar/sessions/project-group.tsx');
  assert.match(group, /machineId=\{underMachine \|\| project\.is_default \? undefined : project\.machine_id\}/);
  const row = read('components/sidebar/sessions/session-row.tsx');
  assert.match(row, /\(list\.rowMachines \|\| conv\.pinned\) && conv\.machine_id && conv\.machine_id !== LOCAL_ID/);
  const item = read('components/sidebar/sessions/conv-item.tsx');
  // The ⋯ takes the place of the agent's mark, or one kept free for it: the row's computer stands still.
  assert.match(item, /<RowMachine id=\{machineId\} name=\{machineName\} \/>/);
  assert.match(item, /machineId && !agent && !activity && !renaming \? <span aria-hidden="true" className="w-\[14px\] shrink-0"/);
  assert.match(item, /a\.machineId === b\.machineId/);
});

test('the sidebar can be dragged wide, and a wide one lays projects out in columns', () => {
  const sidebar = read('components/sidebar/sidebar.tsx');
  assert.match(sidebar, /maxWidth: 1200,/);
  assert.match(sidebar, /maxWindowShare: 0\.6,/);
  assert.match(sidebar, /id="convList" ref=\{convListRef\} className=\{styles\.list \+ " @container [^"]*"\} data-wide-list=\{columns > 0\}/);
  const group = read('components/sidebar/sessions/project-group.tsx');
  // A windowed run measures its undrawn stretch as one stack, so it stays one column.
  assert.match(group, /if \(columns && !windowed\) \{[\s\S]{0,400}projectColumns\(\)\.arrange/);
  // CSS columns would share the cards out anew whenever one changes its height.
  assert.doesNotMatch(group, /columns-\(--list-columns\)/);
  const list = read('components/sidebar/sessions/sessions-list.tsx');
  assert.match(list, /windowed = list\.size > WINDOW_MIN_ROWS && !\(wide && projectMode\)/);
});

test('machine icons reserve green for running sessions and animate monochrome logos in the collapsed rail', () => {
  const icon = read('components/machines/machine-icon.tsx');
  const logo = read('components/machines/system-logo.tsx');
  const rail = read('components/sidebar/rail-summary.tsx');
  const motion = read('app/styles/base/motion.css');
  // Green and red status-dot tokens are reserved for session activity, never machine connection dots.
  assert.doesNotMatch(icon, /--status-working|--status-failed/);
  assert.match(icon, /const offline = state === "disconnected" \|\| state === "error";/);
  assert.match(icon, /data-machine-offline=\{offline \? "" : undefined\}/);
  assert.match(icon, /data-machine-running=\{activeRun \? "" : undefined\}/);
  // Per-logo optically centered offline slashes + rounded Windows panes + 1:1 Ionicons Tux feet.
  assert.match(logo, /maskUnits="userSpaceOnUse"/);
  assert.match(logo, /const MAC_OPTICAL_TRANSFORM = "translate\(0 -1\)";/);
  assert.match(logo, /windows: \[3\.0, 3\.0, 21\.0, 21\.0\]/);
  assert.match(logo, /macos:\s+\[3\.5, 4\.5, 20\.5, 21\.5\]/);
  assert.match(logo, /linux:\s+\[3\.7, 5\.7, 20\.7, 22\.7\]/);
  assert.match(logo, /rx="1\.8" ry="1\.8"/);
  // Each logo swings within the same limits on every platform: the leaf 12 degrees to either side, one pane
  // between 1 and 0.22, a foot from -6 to 18 and from -18 to 6 (tests/ui/rails/rail-summary-motion.test.mjs plays them).
  assert.match(logo, /rotate\(\$\{-12 \* swing\} 12\.05 5\.45\)/);
  assert.match(logo, /first=\{0\.61 \+ 0\.39 \* swing\}/);
  assert.match(logo, /<WalkingTux left=\{6 - 12 \* swing\} right=\{-6 - 12 \* swing\} \/>/);
  // The strip moves by lib/motion/while-seen.ts; no stylesheet animates a logo.
  assert.doesNotMatch(motion, /opAppleLeaf|opWinPane|opTuxFoot|op-machine-run/);
  // Collapsed rail replaces machine running bubbles with logo animations while keeping counts in tooltips.
  assert.match(rail, /running=\{!open && !away && running > 0\}/);
  assert.match(rail, /<MachineIcon[^>]+running=\{!open && !away && running > 0\}[^>]*\/>, 0,/);
  assert.match(rail, /text\("connected", "已连接"\)/);
});

test('sidebar scroller hides the overlay scrollbar and wide detail fold keeps its 8px right inset', () => {
  const sidebar = read('components/sidebar/sidebar.tsx');
  const css = read('components/sidebar/sidebar.module.css');
  assert.match(sidebar, /data-scrollbar="none"[\s\S]{0,120}rail-scroll/);
  assert.match(css, /\.detailFold \{[\s\S]*right: 8px;/);
  assert.doesNotMatch(css, /\.detail\[data-wide-list="true"\] \.detailFold\s*\{\s*right:\s*0;/);
});
