import assert from 'node:assert/strict';
import test from 'node:test';
import { installLoader } from '../_support/load.mjs';
import { installDom } from '../_support/dom.mjs';

installLoader({
  replace: {
    '/lib/i18n/index.ts': 'export const useTranslation=()=>({text:(en)=>en});',
    '/components/ui/dialog.tsx': 'export const Dialog=({open,children})=>open?children:null; export const DialogContent=({children})=>children; export const DialogHeader=DialogContent; export const DialogTitle=DialogContent; export const DialogDescription=DialogContent; export const DialogFooter=DialogContent;',
    '/components/ui/button.tsx': 'import {createElement as h} from "react"; export const Button=({variant,size,...props})=>h("button",props); export const buttonVariants=()=>"";',
    '/components/ui/select.tsx': 'import {createElement as h} from "react"; export const SimpleSelect=({value,onValueChange,options,"aria-label":label})=>h("select",{"aria-label":label,value,onChange:e=>onValueChange(e.target.value)},options.map(o=>h("option",{key:o.value,value:o.value},o.label)));',
    '/components/ui/folder-picker.tsx': 'export const useFolderPicker=()=>({pickFolder:async()=>"/extra",folderPickerDialog:null,manualOpen:false});',
    '/components/solar-icons/index.ts': 'import {createElement as h} from "react"; export const SolarIcon=({name})=>h("i",{"data-icon":name}); export const SOLAR_BODIES={}; export const SOLAR_VIEWBOXES={}; export const solarFillViewBox=()=>"0 0 24 24";',
    '/lib/session-store/session-scope.tsx': 'export const useOptionalScopedSessionId=()=>null;',
    '/lib/runtime-bridge/ui.ts': 'export const closeAllPopovers=()=>{};',
    '/components/ui/popover.tsx': 'export const Popover=({children})=>children;export const PopoverTrigger=Popover;export const PopoverContent=()=>null;',
    '/components/ui/tooltip.tsx': 'export const HoverTip=({children})=>children; export const TipBody=()=>null;',
    '/lib/session-store/index.ts': 'export const useSessionStore=selector=>selector({conversations:{},pendingProjectsByChat:{}});useSessionStore.getState=()=>({conversations:{},pendingProjectsByChat:{}});',
    '/lib/net/ws/ws-request.ts': 'export const wsRequest=async()=>({ok:true});export const wsListen=()=>()=>{};export const wsFire=()=>true;',
  },
});
installDom({ html: '<html><body></body></html>' });

const { createElement: h, act } = await import('react');
const { createRoot } = await import('react-dom/client');
const { ProjectIcon } = await import('../../components/projects/project-icon.tsx');
const { ProjectEditor } = await import('../../components/sidebar/projects/project-editor.tsx');
const {
  useProjectLogoCapabilities,
  resetProjectLogoCapabilitiesCacheForTest,
} = await import('../../lib/projects/project-logo.ts');

test('ProjectIcon renders img when logoUrl is valid and falls back on error', async () => {
  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);

  await act(async () => root.render(h(ProjectIcon, { logoUrl: '/api/projects/p/logo?v=abc', icon: '🔬', size: 20 })));
  const img = host.querySelector('img');
  assert.ok(img);
  assert.equal(img.getAttribute('src'), '/api/projects/p/logo?v=abc');

  await act(async () => img.dispatchEvent(new Event('error')));
  assert.equal(host.querySelector('img'), null);
  assert.equal(host.textContent, '🔬');

  await act(async () => root.render(h(ProjectIcon, { logoUrl: '', icon: '', size: 16, open: true })));
  assert.ok(host.querySelector('[data-icon="folder-open"]'));

  await act(async () => root.unmount());
  host.remove();
});

test('ProjectEditor generates and deletes AI flat logo when image model is available', async () => {
  const calls = [];
  const origFetch = globalThis.fetch;
  globalThis.fetch = async (url, init = {}) => {
    calls.push([String(url), init.method || 'GET', init.body || null]);
    if (String(url) === '/api/projects/logo-capabilities') {
      return {
        ok: true,
        json: async () => ({
          available: true,
          default_model: 'openai/gpt-image-1',
          models: [
            { id: 'openai/gpt-image-1', name: 'GPT Image 1 · OpenAI' },
            { id: 'google/imagen-3', name: 'Imagen 3 · Google' },
          ],
          auto_generate: true,
          generating: [],
        }),
      };
    }
    if (String(url) === '/api/projects/p/logo/generate') {
      return {
        ok: true,
        json: async () => ({
          ok: true,
          logo_url: '/api/projects/p/logo?v=v1',
          logo_version: 'v1',
          project: { id: 'p', name: 'Atlas', path: '/atlas', logo_url: '/api/projects/p/logo?v=v1', logo_version: 'v1' },
        }),
      };
    }
    if (String(url) === '/api/projects/p/logo' && init.method === 'DELETE') {
      return {
        ok: true,
        json: async () => ({
          ok: true,
          project: { id: 'p', name: 'Atlas', path: '/atlas', logo_url: '', logo_version: '' },
        }),
      };
    }
    return { ok: false, status: 404, json: async () => ({}) };
  };

  try {
    const host = document.createElement('div');
    document.body.append(host);
    const root = createRoot(host);
    const saved = [];

    await act(async () => root.render(h(ProjectEditor, {
      project: { id: 'p', name: 'Atlas', path: '/atlas' },
      onClose: () => {},
      onSaved: (p) => saved.push(p),
    })));
    await act(async () => {});

    for (const input of host.querySelectorAll('input')) input.type = 'text';
    const hintInput = host.querySelector('input[placeholder*="visual hint"]');
    assert.ok(hintInput);
    Object.getOwnPropertyDescriptor(Object.getPrototypeOf(hintInput), 'value').set.call(hintInput, 'compass');
    await act(async () => hintInput.dispatchEvent(new Event('input', { bubbles: true })));

    const genBtn = [...host.querySelectorAll('button')].find((b) => b.textContent.includes('Generate flat logo'));
    assert.ok(genBtn);
    await act(async () => genBtn.click());

    assert.equal(calls.some(([u, m]) => u === '/api/projects/p/logo/generate' && m === 'POST'), true);
    const previewImg = host.querySelector('img');
    assert.ok(previewImg);
    assert.equal(previewImg.getAttribute('src'), '/api/projects/p/logo?v=v1');
    assert.equal(saved.at(-1).logo_url, '/api/projects/p/logo?v=v1');

    const delBtn = [...host.querySelectorAll('button')].find((b) => b.textContent.includes('Remove logo'));
    assert.ok(delBtn);
    await act(async () => delBtn.click());

    assert.equal(calls.some(([u, m]) => u === '/api/projects/p/logo' && m === 'DELETE'), true);
    assert.equal(host.querySelector('img'), null);
    assert.equal(saved.at(-1).logo_url, '');

    await act(async () => root.unmount());
    host.remove();
  } finally {
    globalThis.fetch = origFetch;
  }
});

test('useProjectLogoCapabilities coalesces concurrent mounts into a single request', async () => {
  resetProjectLogoCapabilitiesCacheForTest();
  let capabilityCalls = 0;
  const origFetch = globalThis.fetch;
  globalThis.fetch = async (url) => {
    if (String(url) === '/api/projects/logo-capabilities') {
      capabilityCalls += 1;
      return {
        ok: true,
        json: async () => ({
          available: true,
          default_model: 'openai/gpt-image-1',
          models: [{ id: 'openai/gpt-image-1', name: 'GPT Image 1 · OpenAI' }],
          auto_generate: true,
          generating: [],
        }),
      };
    }
    return { ok: false, status: 404, json: async () => ({}) };
  };

  function Consumer({ label }) {
    const { capabilities } = useProjectLogoCapabilities();
    return h('span', { 'data-label': label }, capabilities.default_model || 'none');
  }

  try {
    const host = document.createElement('div');
    document.body.append(host);
    const root = createRoot(host);
    await act(async () => {
      root.render(h('div', null, h(Consumer, { label: 'a' }), h(Consumer, { label: 'b' }), h(Consumer, { label: 'c' })));
    });
    await act(async () => {});

    assert.equal(capabilityCalls, 1);
    assert.deepEqual([...host.querySelectorAll('span')].map((s) => s.textContent), [
      'openai/gpt-image-1',
      'openai/gpt-image-1',
      'openai/gpt-image-1',
    ]);

    await act(async () => root.unmount());
    host.remove();
  } finally {
    globalThis.fetch = origFetch;
    resetProjectLogoCapabilitiesCacheForTest();
  }
});
