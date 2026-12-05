import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';
import { transformSync } from 'esbuild';
import { systemAccessRequired } from '../../lib/access/system-access-result.ts';

const source = transformSync(
  readFileSync(new URL('../../components/chat/messages/runtime/system-access-recovery.tsx', import.meta.url), 'utf8'),
  { loader: 'tsx', format: 'cjs', jsx: 'automatic' },
).code;

const output = { status: 'infeasible', reason_code: 'system_access_required', system_access: [{ id: 'screen_recording', status: 'not_granted' }] };

function harness(autoOpen, responses, result = output, options = {}) {
  let index = 0, dirty = true, mounted = true, resumed = 0, view;
  const calls = [];
  const redirects = [];
  const slots = [], effects = [], timers = new Set(), retries = new Set(), listeners = new Map();
  const react = {
    useState(initial) {
      const i = index++;
      if (!(i in slots)) slots[i] = typeof initial === 'function' ? initial() : initial;
      return [slots[i], (v) => {
        const next = typeof v === 'function' ? v(slots[i]) : v;
        if (next !== slots[i]) { slots[i] = next; dirty = true; }
      }];
    },
    useRef(initial) { const i = index++; return slots[i] ?? (slots[i] = { current: initial }); },
    useEffect(fn, deps) {
      const i = index++;
      const old = slots[i];
      if (!old || deps.some((v, j) => !Object.is(v, old.deps[j]))) {
        slots[i] = { deps, cleanup: old?.cleanup };
        effects.push(() => { slots[i].cleanup?.(); slots[i].cleanup = fn(); });
      }
    },
  };
  const events = {
    addEventListener: (k, v) => listeners.set(k, v),
    removeEventListener: (k, v) => { if (listeners.get(k) === v) listeners.delete(k); },
  };
  const document = { visibilityState: 'visible', ...events };
  const window = {
    location: { hostname: 'localhost', pathname: '/chat', search: '' },
    ...events,
    setInterval: (fn) => { timers.add(fn); return fn; },
    clearInterval: (fn) => timers.delete(fn),
  };
  let text = (en) => en;
  const module = { exports: {} };
  vm.runInNewContext(source, {
    module,
    exports: module.exports,
    AbortController,
    document,
    window,
    // A failed check is asked again later: held here, never fired by a test.
    setTimeout: (fn) => { retries.add(fn); return fn; },
    clearTimeout: (fn) => retries.delete(fn),
    fetch: async (url, req = {}) => {
      calls.push([url, req.method || 'GET']);
      const next = responses.shift();
      if (!next) throw new Error('Unexpected request');
      return typeof next === 'function' ? next() : next;
    },
    require: (name) => {
      if (name === 'react') return react;
      if (name === 'react/jsx-runtime') return { jsx: (type, props) => ({ type, props }), jsxs: (type, props) => ({ type, props }) };
      if (name.includes('i18n')) return { useTranslation: () => ({ text }) };
      if (name.includes('open-permissions-settings')) {
        return {
          currentReturnPath: () => '/chat',
          openPermissionsSettings: (ctx, opts) => {
            redirects.push({ ctx, opts });
            return options.hasNavigate ?? true;
          },
        };
      }
      return { systemAccessRequired };
    },
  });
  const Component = module.exports.SystemAccessRecovery;
  async function flush() {
    for (let n = 0; n < 50; n++) {
      if (dirty && mounted) {
        dirty = false;
        index = 0;
        view = Component({ output: result, autoOpen, onAutoOpen: () => resumed++ });
        while (effects.length) effects.shift()();
      }
      await new Promise((resolve) => setImmediate(resolve));
      if (!dirty && !effects.length) return;
    }
    throw new Error('Recovery did not settle');
  }
  return {
    flush,
    focus: async () => { listeners.get('focus')?.(); await flush(); },
    language: async () => { text = (en) => en; dirty = true; await flush(); },
    poll: async () => { for (const fn of timers) fn(); await flush(); },
    unmount: () => { mounted = false; for (const slot of slots) slot?.cleanup?.(); },
    get calls() { return calls; },
    get redirects() { return redirects; },
    get resumed() { return resumed; },
    get view() { return view; },
    get timers() { return timers.size + retries.size; },
  };
}

const grant = () => ({ ok: true, json: async () => ({ capabilities: [{ id: 'screen_recording', status: 'granted' }] }) });

test('actual recovery never retries the function after failed or successful checks', async () => {
  const h = harness(true, [grant(), { ok: false, status: 503 }, grant(), grant(), grant()]);
  await h.flush(); assert.equal(h.resumed, 1);
  await h.poll(); assert.equal(h.resumed, 1);
  await h.poll(); assert.equal(h.resumed, 1);
  assert.equal(h.calls.some(([, method]) => method === 'POST'), false);
  assert.equal(h.redirects.length, 0);
  h.unmount(); assert.equal(h.timers, 0);
});

test('historical mounted recovery never resumes and renders no Continue action', async () => {
  const h = harness(false, [grant()]);
  await h.flush();
  assert.equal(h.resumed, 0);
  assert.equal(h.timers, 0);
  const rendered = JSON.stringify(h.view);
  assert.equal(rendered.includes('Continue task'), false);
  assert.equal(rendered.includes('section'), false);
  h.unmount();
});

test('unmount during the final check does not dispatch a retry', async () => {
  let release; const pending = new Promise((resolve) => { release = resolve; });
  const h = harness(true, [grant(), () => pending]);
  await h.flush(); h.unmount(); release(grant()); await h.flush();
  assert.equal(h.resumed, 1);
  assert.equal(h.timers, 0);
});

test('changing language during a check never dispatches a continuation', async () => {
  let release; const pending = new Promise((resolve) => { release = resolve; });
  const h = harness(true, [grant(), () => pending, grant(), grant()]);
  await h.flush();
  await h.language(); release(grant()); await h.flush();
  assert.equal(h.resumed, 1);
  h.unmount();
});

test('native denial never prompts automatically; later grant remains worker-owned', async () => {
  const denied = { ok: true, json: async () => ({ capabilities: [{ id: 'screen_recording', status: 'not_granted', can_request: true }] }) };
  const requested = { ok: true, json: async () => ({ id: 'screen_recording', status: 'not_granted', can_request: true }) };
  const h = harness(true, [denied, requested, denied, denied, grant()]);
  await h.flush(); await h.poll(); await h.poll();
  assert.equal(h.calls.filter(([, method]) => method === 'POST').length, 0);
  assert.equal(h.resumed, 1);
  assert.equal(h.redirects.length, 1);
  assert.equal(h.redirects[0].opts?.auto, true);
  h.unmount();
});

test('unknown capability status never triggers an authorization request or redirect', async () => {
  const h = harness(true, [{ ok: true, json: async () => ({ capabilities: [{ id: 'screen_recording', status: 'unknown', can_request: false }] }) }]);
  await h.flush();
  assert.equal(h.calls.some(([, method]) => method === 'POST'), false);
  assert.equal(h.redirects.length, 0);
  assert.match(JSON.stringify(h.view), /Needs screen_recording/);
  h.unmount();
});

test('operation-scoped access does not offer a global settings action', async () => {
  const fileOutput = { status: 'infeasible', reason_code: 'system_access_required', system_access: [{ id: 'file_read', status: 'unknown' }] };
  const h = harness(true, [{ ok: true, json: async () => ({ capabilities: [{ id: 'file_read', status: 'unknown', settings_available: false }] }) }], fileOutput);
  await h.flush();
  assert.equal(h.calls.some(([, method]) => method === 'POST'), false);
  assert.equal(h.redirects.length, 0);
  assert.equal(JSON.stringify(h.view).includes('Open Permissions'), false);
  h.unmount();
});

test('an unknown required capability is read-only until the registry reports it', async () => {
  const staleOutput = { status: 'infeasible', reason_code: 'system_access_required', system_access: [{ id: 'stale_capability', status: 'not_granted' }] };
  const h = harness(true, [{ ok: true, json: async () => ({ capabilities: [] }) }], staleOutput);
  await h.flush();
  assert.equal(h.calls.some(([, method]) => method === 'POST'), false);
  assert.equal(h.redirects.length, 0);
  assert.equal(JSON.stringify(h.view).includes('Open Permissions'), false);
  h.unmount();
});

test('autoOpen only arms visible recovery and never requests native access', async () => {
  const denied = { ok: true, json: async () => ({ capabilities: [{ id: 'calendar', status: 'not_granted', can_request: true }] }) };
  const h = harness(true, [denied, denied, denied]);
  await h.flush(); await h.poll();
  assert.equal(h.calls.some(([, method]) => method === 'POST'), false);
  h.unmount();
});

test('nothing checks on a timer; coming back to the window checks again', async () => {
  const denied = { ok: true, json: async () => ({ capabilities: [{ id: 'screen_recording', status: 'not_granted', settings_available: true }] }) };
  const h = harness(true, [denied, grant()]);
  await h.flush();
  assert.equal(h.calls.length, 1);
  assert.equal(h.timers, 0, 'no interval or retry is waiting while the user grants access');
  await h.focus();
  assert.equal(h.calls.length, 2);
  assert.equal(h.calls.some(([, method]) => method === 'POST'), false);
  h.unmount();
});

test('one line names the missing pane and clicking Open Permissions navigates to Settings -> Permissions', async () => {
  const denied = { ok: true, json: async () => ({ capabilities: [{ id: 'accessibility', status: 'not_granted', can_request: true, request_mode: 'native', settings_guide: true, settings_label: 'Accessibility', settings_label_zh: '辅助功能' }] }) };
  const out = { status: 'infeasible', reason_code: 'system_access_required', system_access: [{ id: 'accessibility', status: 'not_granted' }] };
  const h = harness(false, [denied], out);
  await h.flush();
  const view = JSON.stringify(h.view);
  assert.match(view, /Needs Accessibility/);
  for (const old of ['Set up all', 'Request', 'Open Settings', 'Not authorized']) assert.equal(view.includes(old), false, old);
  const find = (node) => {
    if (!node || typeof node !== 'object') return null;
    if (node.props?.onClick) return node;
    for (const child of [].concat(node.props?.children ?? [], node.props?.label ?? [])) {
      const hit = find(child);
      if (hit) return hit;
    }
    return null;
  };
  const button = find(h.view);
  assert.ok(button, 'one Open Permissions button');
  button.props.onClick();
  await h.flush();
  assert.equal(h.calls.filter(([, m]) => m === 'POST').length, 0);
  assert.deepEqual(JSON.parse(JSON.stringify(h.redirects)), [{
    ctx: { capabilities: ['accessibility'], returnTo: '/chat', source: 'wait' },
  }]);
  h.unmount();
});

test('autoOpen redirects once for a verified live missing capability without POSTing OS prompts', async () => {
  const denied = { ok: true, json: async () => ({ capabilities: [{ id: 'screen_recording', status: 'not_granted', request_mode: 'native', can_request: true }] }) };
  const out = { status: 'infeasible', reason_code: 'system_access_required', system_access: [{ id: 'screen_recording', status: 'not_granted' }] };
  const h = harness(true, [denied, denied], out);
  await h.flush();
  await h.focus();
  assert.equal(h.redirects.length, 1);
  assert.deepEqual(JSON.parse(JSON.stringify(h.redirects[0])), {
    ctx: { capabilities: ['screen_recording'], returnTo: '/chat', source: 'wait' },
    opts: { auto: true },
  });
  assert.equal(h.calls.some(([, m]) => m === 'POST'), false);
  h.unmount();
});

test('restart_required shows applying status without asking System Settings again', async () => {
  const stale = { ok: true, json: async () => ({ capabilities: [{ id: 'screen_recording', status: 'granted', restart_required: true }] }) };
  const out = { status: 'infeasible', reason_code: 'system_access_required', system_access: [{ id: 'screen_recording', status: 'not_granted' }] };
  const h = harness(false, [stale], out);
  await h.flush();
  const view = JSON.stringify(h.view);
  assert.match(view, /Applying Screen Recording permission/);
  assert.equal(view.includes('System access is ready.'), false);
  assert.equal(h.calls.some(([, m]) => m === 'POST'), false);
  h.unmount();
});
