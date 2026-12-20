import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';
import { transformSync } from 'esbuild';

function loadTsx(relativePath, stubs = {}, globals = {}) {
  const source = transformSync(
    readFileSync(new URL(relativePath, import.meta.url), 'utf8'),
    { loader: 'tsx', format: 'cjs', jsx: 'automatic' },
  ).code;
  const module = { exports: {} };
  const react = {
    useState: (v) => [typeof v === 'function' ? v() : v, () => {}],
    useEffect: () => {},
    useCallback: (fn) => fn,
  };
  vm.runInNewContext(source, {
    module,
    exports: module.exports,
    URLSearchParams,
    Event,
    require: (name) => {
      if (name === 'react') return react;
      if (name === 'react/jsx-runtime') return { jsx: (t, p) => ({ t, p }), jsxs: (t, p) => ({ t, p }) };
      if (name in stubs) return stubs[name];
      return new Proxy({}, { get: (_t, prop) => () => ({ type: String(prop) }) });
    },
    ...globals,
  });
  return module.exports;
}

const dialogMod = loadTsx('../../components/settings/devices/this-computer-dialog.tsx');
const onboardingMod = loadTsx('../../components/settings/devices/first-run-permissions.tsx', {
  './this-computer-dialog': dialogMod,
});

test('switchable includes macOS native and Windows settings capabilities while excluding unsupported', () => {
  const rows = [
    { id: 'desktop_session', status: 'granted', request_mode: 'none' },
    { id: 'screen_recording', status: 'granted', request_mode: 'native' },
    { id: 'microphone', status: 'not_granted', request_mode: 'settings' },
    { id: 'calendar', status: 'unsupported', request_mode: 'native' },
  ];
  assert.deepEqual([...dialogMod.switchable(rows).map((r) => r.id)], ['screen_recording', 'microphone']);
  assert.deepEqual([...dialogMod.displayable(rows).map((r) => r.id)], ['desktop_session', 'screen_recording', 'microphone']);
});

test('permissionsReady respects restart_required and Linux desktop_session fallback', () => {
  assert.equal(dialogMod.permissionsReady(undefined), null);
  assert.equal(
    dialogMod.permissionsReady([
      { id: 'screen_recording', status: 'granted', request_mode: 'native', restart_required: true },
      { id: 'accessibility', status: 'granted', request_mode: 'native' },
    ]),
    false,
  );
  assert.equal(
    dialogMod.permissionsReady([
      { id: 'desktop_session', status: 'granted', request_mode: 'none' },
      { id: 'screen_recording', status: 'unsupported', request_mode: 'native' },
    ]),
    true,
  );
  assert.equal(
    dialogMod.permissionsReady([
      { id: 'desktop_session', status: 'unsupported', request_mode: 'none' },
    ]),
    false,
  );
});

test('shouldOpenFirstRunOnboarding triggers only on Darwin with missing or restarting core grants', () => {
  assert.equal(onboardingMod.shouldOpenFirstRunOnboarding(null), false);
  assert.equal(
    onboardingMod.shouldOpenFirstRunOnboarding({
      platform: 'Linux',
      host: 'box',
      executable: '/usr/bin/python',
      capabilities: [{ id: 'accessibility', status: 'not_granted' }],
    }),
    false,
  );
  assert.equal(
    onboardingMod.shouldOpenFirstRunOnboarding({
      platform: 'Darwin',
      host: 'mac',
      executable: '/Applications/OpenProgram.app',
      capabilities: [
        { id: 'accessibility', status: 'granted' },
        { id: 'screen_recording', status: 'not_granted' },
      ],
    }),
    true,
  );
  assert.equal(
    onboardingMod.shouldOpenFirstRunOnboarding({
      platform: 'Darwin',
      host: 'mac',
      executable: '/Applications/OpenProgram.app',
      process_restart_required: true,
      capabilities: [
        { id: 'accessibility', status: 'granted' },
        { id: 'screen_recording', status: 'granted', restart_required: true },
      ],
    }),
    true,
  );
  assert.equal(
    onboardingMod.shouldOpenFirstRunOnboarding({
      platform: 'Darwin',
      host: 'mac',
      executable: '/Applications/OpenProgram.app',
      process_restart_required: false,
      capabilities: [
        { id: 'accessibility', status: 'granted' },
        { id: 'screen_recording', status: 'granted', restart_required: false },
        { id: 'calendar', status: 'not_granted' },
      ],
    }),
    false,
  );
});

test('open-permissions-settings builds URLs, sanitizes returnTo, and gates auto navigation on hasNavigate', () => {
  const navigated = [];
  const replaced = [];
  const dispatched = [];
  let routerMounted = false;
  const fakeWindow = {
    location: { pathname: '/chat', search: '?conv=123' },
    history: { replaceState: (_s, _t, url) => replaced.push(url) },
    dispatchEvent: (ev) => dispatched.push(ev.type),
  };
  const navMod = loadTsx('../../lib/access/open-permissions-settings.ts', {
    '@/lib/nav/navigate': {
      hasNavigate: () => routerMounted,
      navigate: (url) => navigated.push(url),
    },
  }, { window: fakeWindow });

  assert.equal(navMod.sanitizeReturnTo('/chat?conv=1'), '/chat?conv=1');
  assert.equal(navMod.sanitizeReturnTo('//evil.example'), null);
  assert.equal(navMod.sanitizeReturnTo('https://evil.example'), null);
  assert.equal(navMod.sanitizeReturnTo('/settings/permissions?need=a'), null);

  assert.equal(
    navMod.buildPermissionsSettingsUrl({
      capabilities: ['accessibility', 'screen_recording', 'accessibility'],
      targetApp: ' Safari ',
      returnTo: '/chat?conv=1',
      source: 'wait',
    }),
    '/settings/permissions?need=accessibility%2Cscreen_recording&app=Safari&returnTo=%2Fchat%3Fconv%3D1&source=wait',
  );

  assert.equal(
    navMod.openPermissionsSettings({ capabilities: ['screen_recording'], returnTo: '/chat', source: 'startup' }, { auto: true }),
    false,
  );
  assert.equal(navigated.length, 0);

  routerMounted = true;
  assert.equal(
    navMod.openPermissionsSettings({ capabilities: ['screen_recording'], returnTo: '/chat', source: 'wait' }, { auto: true }),
    true,
  );
  assert.equal(navigated[0], '/settings/permissions?need=screen_recording&returnTo=%2Fchat&source=wait');
  assert.deepEqual(dispatched, [navMod.PERMISSIONS_CONTEXT_EVENT]);

  fakeWindow.location.pathname = '/settings/permissions';
  assert.equal(
    navMod.openPermissionsSettings({ capabilities: ['microphone'], returnTo: '/agents', source: 'recording' }),
    true,
  );
  assert.equal(replaced[0], '/settings/permissions?need=microphone&returnTo=%2Fagents&source=recording');
});

test('FirstRunPermissions renders null and PermissionsSettings handles redirect context cleanly', () => {
  assert.equal(onboardingMod.FirstRunPermissions(), null);

  const pageMod = loadTsx('../../components/settings/permissions-settings.tsx', {
    './devices/this-computer-dialog': dialogMod,
    '@/lib/access/open-permissions-settings': {
      PERMISSIONS_CONTEXT_EVENT: 'op:permissions-context',
      clearPermissionsRedirectContext: () => {},
      readPermissionsRedirectContext: () => ({
        capabilities: ['screen_recording'],
        targetApp: 'Safari',
        returnTo: '/chat',
        source: 'wait',
      }),
    },
    '@/lib/nav/navigate': { navigate: () => {} },
    '@tanstack/react-query': {
      useQuery: () => ({
        data: {
          platform: 'Darwin',
          host: 'mac',
          executable: '/Applications/OpenProgram.app',
          identity: { bundle_id: 'ai.openprogram.desktop' },
          capabilities: [
            { id: 'accessibility', status: 'granted', request_mode: 'native' },
            { id: 'screen_recording', status: 'not_granted', request_mode: 'native' },
          ],
        },
        isLoading: false,
        isFetching: false,
        isError: false,
        refetch: async () => {},
      }),
    },
    '@/lib/i18n': { useTranslation: () => ({ text: (en) => en, t: (k) => k }) },
    '@/lib/prefs/settings-cache': { useSettingsData: () => ({ settings: [] }) },
    '@/lib/desktop/desktop-bridge': { desktopBridge: () => ({ isDesktop: true, relaunchForPermissions: async () => {} }) },
    './settings-ui': {
      SettingsPage: (p) => ({ type: 'SettingsPage', p }),
      SettingsSection: (p) => ({ type: 'SettingsSection', p }),
      SettingsRow: (p) => ({ type: 'SettingsRow', p }),
    },
  });
  assert.equal(typeof pageMod.PermissionsSettings, 'function');
  const rendered = pageMod.PermissionsSettings();
  assert.equal(rendered.p.title, 'Permissions');
  const serialized = JSON.stringify(rendered);
  assert.match(serialized, /Back/);
  assert.match(serialized, /Turn on needed/);
  assert.match(serialized, /Requested/);

  const layoutSrc = readFileSync(
    new URL('../../components/settings/settings-tabs-layout.tsx', import.meta.url),
    'utf8',
  );
  assert.match(layoutSrc, /href:\s*"\/settings\/permissions"/);
  const paletteSrc = readFileSync(
    new URL('../../components/command-palette.tsx', import.meta.url),
    'utf8',
  );
  assert.match(paletteSrc, /path:\s*"\/settings\/permissions"/);
  const machinesSrc = readFileSync(
    new URL('../../components/settings/machines-settings.tsx', import.meta.url),
    'utf8',
  );
  assert.equal(machinesSrc.includes('ThisComputerDialog'), false);
  assert.match(machinesSrc, /openPermissionsSettings/);
});

test('PermissionsSettings renders computer_use.allow_any_app Switch alongside paired_devices in EN and ZH', () => {
  assert.equal(dialogMod.ALLOW_ANY_APP, 'computer_use.allow_any_app');
  assert.equal(typeof dialogMod.updateAllowAnyAppSetting, 'function');

  for (const [lang, expectedLabel, expectedDesc] of [
    ['en', 'Allow operating any application', 'refused list'],
    ['zh', '允许操作任意应用', '拒绝列表中的应用仍然拒绝'],
  ]) {
    const pageMod = loadTsx('../../components/settings/permissions-settings.tsx', {
      './devices/this-computer-dialog': dialogMod,
      '@/lib/access/open-permissions-settings': {
        PERMISSIONS_CONTEXT_EVENT: 'op:permissions-context',
        clearPermissionsRedirectContext: () => {},
        readPermissionsRedirectContext: () => null,
      },
      '@/lib/nav/navigate': { navigate: () => {} },
      '@tanstack/react-query': {
        useQuery: () => ({
          data: { platform: 'Darwin', host: 'mac', capabilities: [] },
          isLoading: false,
          isFetching: false,
          isError: false,
          refetch: async () => {},
        }),
      },
      '@/lib/i18n': { useTranslation: () => ({ text: (en, zh) => (lang === 'zh' ? zh : en), t: (k) => k }) },
      '@/lib/prefs/settings-cache': {
        useSettingsData: () => ({
          settings: [
            { key: 'computer_use.allow_any_app', value: true },
            { key: 'computer_use.paired_devices', value: false },
          ],
        }),
      },
      '@/lib/desktop/desktop-bridge': { desktopBridge: () => null },
      './settings-ui': {
        SettingsPage: (p) => ({ type: 'SettingsPage', p }),
        SettingsSection: (p) => ({ type: 'SettingsSection', p }),
        SettingsRow: (p) => ({ type: 'SettingsRow', p }),
      },
      '@/components/ui/switch': {
        Switch: (p) => ({ type: 'Switch', p }),
      },
    });
    const rendered = pageMod.PermissionsSettings();
    const serialized = JSON.stringify(rendered);
    assert.match(serialized, new RegExp(expectedLabel));
    assert.match(serialized, new RegExp(expectedDesc));
    assert.match(serialized, /computer_use\.allow_any_app/);
    assert.match(serialized, /computer_use\.paired_devices/);
  }
});
