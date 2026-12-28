import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';
import { transformSync } from 'esbuild';

function loadTsx(relativePath, stubs = {}, hooks = {}) {
  const source = transformSync(
    readFileSync(new URL(relativePath, import.meta.url), 'utf8'),
    { loader: 'tsx', format: 'cjs', jsx: 'automatic' },
  ).code;
  const module = { exports: {} };
  const react = {
    useState: (v) => [typeof v === 'function' ? v() : v, () => {}],
    useEffect: () => {},
    useCallback: (fn) => fn,
    useRef: (v) => ({ current: v }),
    useId: () => 'test-id',
    ...hooks,
  };
  vm.runInNewContext(source, {
    module,
    exports: module.exports,
    require: (name) => {
      if (name === 'react') return react;
      if (name === 'react/jsx-runtime') return { jsx: (t, p) => ({ t, p }), jsxs: (t, p) => ({ t, p }) };
      if (name in stubs) return stubs[name];
      return new Proxy({}, { get: (_t, prop) => (p) => ({ type: String(prop), p }) });
    },
  });
  return module.exports;
}

function walkTree(node, visit) {
  if (!node || typeof node !== 'object') return;
  if (Array.isArray(node)) {
    for (const item of node) walkTree(item, visit);
    return;
  }
  visit(node);
  if (node.p) {
    walkTree(node.p.children, visit);
    walkTree(node.p.label, visit);
    walkTree(node.p.action, visit);
  }
}

test('ProjectConfigSection defaults permission_mode to bypass before WS responds and lists bypass first', () => {
  const selects = [];
  const mod = loadTsx('../../components/projects/project-config-section.tsx', {
    '@/lib/i18n': { useTranslation: () => ({ text: (en) => en }) },
    '@/components/ui/select': {
      SimpleSelect: (props) => {
        selects.push(props);
        return { type: 'SimpleSelect', p: props };
      },
    },
    '@/components/settings/settings-ui': {
      SettingsSection: (p) => ({ type: 'SettingsSection', p }),
      SettingsRow: (p) => ({ type: 'SettingsRow', p }),
    },
    '@/lib/net/ws/ws-request': { wsRequest: async () => null },
    '@/lib/net/ws/socket': { getSocket: () => null },
  });

  const tree = mod.ProjectConfigSection({ projectId: 'proj-1' });
  const renderAll = (n) => {
    if (!n || typeof n !== 'object') return;
    if (Array.isArray(n)) return n.forEach(renderAll);
    if (typeof n.t === 'function') renderAll(n.t(n.p));
    else if (n.p) renderAll(n.p.children);
  };
  renderAll(tree);

  const permSelect = selects.find((s) => s['aria-label'] === 'Default permission mode');
  assert.ok(permSelect, 'expected Default permission mode select');
  assert.equal(permSelect.value, 'bypass');
  assert.equal(permSelect.options[0].value, 'bypass');

  const effortSelect = selects.find((s) => s['aria-label'] === 'Default thinking');
  assert.ok(effortSelect, 'expected Default thinking select');
  assert.deepEqual(
    Array.from(effortSelect.options, (o) => o.value),
    ['off', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra', 'persistent'],
  );
});

test('SecurityPolicySection renders core rules upfront and collapses advanced diagnostics inside MotionDrawer by default', () => {
  const wsCalls = [];
  const drawers = [];
  const triggers = [];
  const labels = [];

  const mod = loadTsx('../../components/settings/sections/security-policy-section.tsx', {
    '@/lib/i18n': { useTranslation: () => ({ text: (en) => en }) },
    '@/lib/i18n/format': { dateText: () => '2026-01-01' },
    '@/lib/utils': { cn: (...parts) => parts.filter(Boolean).join(' ') },
    '@/lib/computer-use/computer-use-rule': { computerUseRuleApp: () => null },
    '@/lib/abilities/kept-read': { retryDelay: () => 100 },
    '@/lib/net/ws/ws-request': {
      wsRequest: async (action) => {
        wsCalls.push(action);
        return { status: 'ok', deny: [], ask: [], allow: [] };
      },
    },
    '@/components/ui/disclosure-motion': {
      MotionDrawer: (p) => {
        drawers.push(p);
        return { type: 'MotionDrawer', p };
      },
      MorphLabel: (p) => {
        labels.push(p);
        return { type: 'MorphLabel', p };
      },
    },
    '@/components/ui/button': {
      Button: (p) => {
        if ('aria-expanded' in p) triggers.push(p);
        return { type: 'Button', p };
      },
    },
    '@/components/ui/badge': { Badge: (p) => ({ type: 'Badge', p }) },
    '@/components/ui/input': { Input: (p) => ({ type: 'Input', p }) },
    '@/components/ui/select': { SimpleSelect: (p) => ({ type: 'SimpleSelect', p }) },
    '@/components/ui/manage-page': { ManageIconButton: (p) => ({ type: 'ManageIconButton', p }) },
    '@/components/settings/settings-ui': {
      SettingsSection: (p) => ({ type: 'SettingsSection', p }),
      SettingsRow: (p) => ({ type: 'SettingsRow', p }),
    },
  });

  const outer = mod.SecurityPolicySection();
  const panel = outer.t(outer.p);
  const inner = panel.t(panel.p);

  const expand = (n) => {
    if (!n || typeof n !== 'object') return;
    if (Array.isArray(n)) return n.forEach(expand);
    if (typeof n.t === 'function') expand(n.t(n.p));
    else if (n.p) {
      expand(n.p.children);
      expand(n.p.label);
      expand(n.p.action);
    }
  };
  expand(inner);

  assert.equal(drawers.length, 1, 'expected a single top-level MotionDrawer for advanced diagnostics');
  assert.equal(drawers[0].open, false, 'advanced diagnostics drawer must start closed');
  assert.equal(triggers.length, 1, 'expected one disclosure trigger button');
  assert.equal(triggers[0]['aria-expanded'], false);
  assert.equal(triggers[0]['aria-controls'], drawers[0].id);
  assert.equal(labels.some((l) => /Show advanced tools/.test(l.text)), true);

  // Opening the drawer triggers lazy diagnostics fetch (presets + posture + audit),
  // whereas initial closed render makes zero posture/audit WS calls.
  assert.deepEqual(wsCalls, []);
  triggers[0].onClick();
  assert.deepEqual(wsCalls, [
    'list_permission_presets',
    'get_security_posture',
    'list_security_audit_events',
  ]);

  // Verify the rendered tree still exposes the core Deny/Ask/Allow inputs upfront.
  const serialized = JSON.stringify(inner);
  assert.match(serialized, /Deny/);
  assert.match(serialized, /Ask/);
  assert.match(serialized, /Allow/);
});

test('SecurityPolicySection guards IME Enter, caches diagnostics after load, and avoids flashing empty audit log while loading', async () => {
  const wsCalls = [];
  const stateValues = new Map();
  let stateIndex = 0;
  let refIndex = 0;
  const refs = new Map();
  const inputs = [];
  const triggers = [];

  const renderPanel = () => {
    stateIndex = 0;
    refIndex = 0;
    inputs.length = 0;
    triggers.length = 0;
    const mod = loadTsx('../../components/settings/sections/security-policy-section.tsx', {
      '@/lib/i18n': { useTranslation: () => ({ text: (en) => en }) },
      '@/lib/i18n/format': { dateText: () => '2026-01-01' },
      '@/lib/utils': { cn: (...parts) => parts.filter(Boolean).join(' ') },
      '@/lib/computer-use/computer-use-rule': { computerUseRuleApp: () => null },
      '@/lib/abilities/kept-read': { retryDelay: () => 100 },
      '@/lib/net/ws/ws-request': {
        wsRequest: async (action) => {
          wsCalls.push(action);
          if (action === 'list_permission_presets') return { status: 'ok', presets: [] };
          if (action === 'get_security_posture') return { status: 'ok', level: 'standard', checks: [] };
          if (action === 'list_security_audit_events') return { status: 'ok', events: [] };
          return { status: 'ok', deny: [], ask: [], allow: [] };
        },
      },
      '@/components/ui/disclosure-motion': {
        MotionDrawer: (p) => ({ type: 'MotionDrawer', p }),
        MorphLabel: (p) => ({ type: 'MorphLabel', p }),
      },
      '@/components/ui/button': {
        Button: (p) => {
          if ('aria-expanded' in p) triggers.push(p);
          return { type: 'Button', p };
        },
      },
      '@/components/ui/badge': { Badge: (p) => ({ type: 'Badge', p }) },
      '@/components/ui/input': {
        Input: (p) => {
          inputs.push(p);
          return { type: 'Input', p };
        },
      },
      '@/components/ui/select': { SimpleSelect: (p) => ({ type: 'SimpleSelect', p }) },
      '@/components/ui/manage-page': { ManageIconButton: (p) => ({ type: 'ManageIconButton', p }) },
      '@/components/settings/settings-ui': {
        SettingsSection: (p) => ({ type: 'SettingsSection', p }),
        SettingsRow: (p) => ({ type: 'SettingsRow', p }),
      },
    }, {
      useState: (init) => {
        const idx = stateIndex++;
        if (!stateValues.has(idx)) {
          stateValues.set(idx, typeof init === 'function' ? init() : init);
        }
        return [
          stateValues.get(idx),
          (next) => {
            stateValues.set(idx, typeof next === 'function' ? next(stateValues.get(idx)) : next);
          },
        ];
      },
      useRef: (init) => {
        const idx = refIndex++;
        if (!refs.has(idx)) refs.set(idx, { current: init });
        return refs.get(idx);
      },
    });
    const outer = mod.SecurityPolicySection();
    const panel = outer.t(outer.p);
    const inner = panel.t(panel.p);
    const expand = (n) => {
      if (!n || typeof n !== 'object') return;
      if (Array.isArray(n)) return n.forEach(expand);
      if (typeof n.t === 'function') expand(n.t(n.p));
      else if (n.p) {
        expand(n.p.children);
        expand(n.p.label);
        expand(n.p.action);
      }
    };
    expand(inner);
    return inner;
  };

  // Seed draft text for Deny rule and press Enter while IME composing: must NOT call add_permission_rule.
  renderPanel();
  inputs[0].onChange({ target: { value: 'bash(rm:*)' } });
  renderPanel();
  inputs[0].onKeyDown({ key: 'Enter', nativeEvent: { isComposing: true }, keyCode: 13 });
  inputs[0].onKeyDown({ key: 'Enter', nativeEvent: { isComposing: false }, keyCode: 229 });
  assert.equal(wsCalls.includes('add_permission_rule'), false);
  inputs[0].onKeyDown({ key: 'Enter', nativeEvent: { isComposing: false }, keyCode: 13 });
  assert.equal(wsCalls.includes('add_permission_rule'), true);

  // Open drawer -> loads diagnostics once and shows loading text instead of empty state while loading.
  wsCalls.length = 0;
  triggers[0].onClick();
  const whileLoading = JSON.stringify(renderPanel());
  assert.match(whileLoading, /Loading security diagnostics/);
  assert.doesNotMatch(whileLoading, /No security audit events recorded yet/);
  await new Promise((r) => setTimeout(r, 0));
  assert.deepEqual(wsCalls, [
    'list_permission_presets',
    'get_security_posture',
    'list_security_audit_events',
  ]);

  // Close and reopen drawer: must NOT refetch all 3 endpoints again once loaded.
  wsCalls.length = 0;
  renderPanel();
  triggers[0].onClick(); // close
  renderPanel();
  triggers[0].onClick(); // reopen
  await new Promise((r) => setTimeout(r, 0));
  assert.deepEqual(wsCalls, []);
});
