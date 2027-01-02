import assert from 'node:assert/strict';
import test from 'node:test';
import { registerHooks } from 'node:module';
import { parseHTML } from 'linkedom';
import React, { act } from 'react';
import { createRoot } from 'react-dom/client';

const mocks = {
  '@/lib/format-utils/toast': 'export const showToast = (m) => globalThis.voiceProbe.toasts.push(m);',
  '@/lib/i18n': 'export const useTranslation = () => ({ text: (en) => en, t: (en) => en });',
  '@/lib/voice/segmenter': 'export const joinPhrase = (before, phrase) => { const t = String(phrase || "").trim(); return !t ? "" : before ? " " + t : t; };',
  '@/lib/voice/recorder': `export class VoiceRecorder {
    constructor(callbacks) {
      this.callbacks = callbacks;
      globalThis.voiceProbe.recorders.push(this);
      this.released = false;
      this.stopped = false;
    }
    start() { return globalThis.voiceProbe.mic.promise; }
    emit(wav = new Blob(['phrase'])) { this.callbacks?.onPhrase?.(wav); }
    stop() {
      this.stopped = true;
      if (globalThis.voiceProbe.flushPhrase) {
        const phrase = globalThis.voiceProbe.flushPhrase;
        globalThis.voiceProbe.flushPhrase = null;
        this.callbacks?.onPhrase?.(phrase);
      }
      this.released = true;
    }
    cancel() { this.released = true; }
  }`,
  '../../../../lib/voice/cloud-consent.ts': `export const askForCloud = (ids) => { const p = globalThis.voiceProbe;
    p.asked.push(ids); p.stateWhenAsked = p.hook.state; return p.consent.promise; };`,
};
registerHooks({
  resolve(specifier, context, next) {
    if (mocks[specifier]) return { url: 'data:text/javascript,' + encodeURIComponent(mocks[specifier]), shortCircuit: true };
    if (specifier === '@/lib/net/error-text') return next(new URL('../../../lib/net/error-text.ts', import.meta.url).href, context);
    return next(specifier, context);
  },
});
const { window } = parseHTML('<!doctype html><html><body></body></html>');
Object.assign(globalThis, { window, document: window.document, IS_REACT_ACT_ENVIRONMENT: true });
globalThis.requestAnimationFrame ??= (fn) => setTimeout(fn, 0);
const { useVoiceInput } = await import('../../../components/chat/composer/voice/use-voice-input.ts');

function deferred() {
  let resolve, reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  promise.catch(() => {});
  return { promise, resolve, reject };
}

async function fixture(fn, { initialInput = '', focusOnStart = false, mayAsk } = {}) {
  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  const probe = {
    toasts: [],
    recorders: [],
    sent: [],
    transcribeCalls: [],
    flushPhrase: null,
    hook: null,
    input: initialInput,
    mic: deferred(),
    asked: [],
    consent: deferred(),
    setOwner: null,
    setInput: null,
  };
  globalThis.voiceProbe = probe;
  const status = deferred();
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    if (String(url).includes('/api/voice/transcribe')) {
      const d = deferred();
      probe.transcribeCalls.push({ url, body: init?.body, ...d });
      return d.promise;
    }
    return { json: () => status.promise };
  };
  const textareaRef = { current: null };
  const wrapperRef = { current: null };
  function Probe() {
    const [input, setInput] = React.useState(initialInput);
    const [owner, setOwner] = React.useState('chat-a');
    probe.input = input;
    probe.setInput = setInput;
    probe.setOwner = setOwner;
    probe.hook = useVoiceInput({ textareaRef, input, setInput, wrapperRef, owner, focusOnStart, mayAsk });
    const handledSeq = React.useRef(0);
    React.useEffect(() => {
      const ready = probe.hook?.sendReady;
      if (!ready || ready.seq === handledSeq.current) return;
      handledSeq.current = ready.seq;
      if (ready.owner !== owner) return;
      probe.sent.push({ text: input, mode: ready.mode, owner: ready.owner });
    }, [probe.hook?.sendReady, owner, input]);
    return null;
  }
  await act(async () => root.render(React.createElement(Probe)));
  let mounted = true;
  const unmount = async () => { mounted = false; await act(async () => root.unmount()); };
  try {
    await fn({ probe, status, wrapperRef, textareaRef, unmount });
  } finally {
    globalThis.fetch = originalFetch;
    if (mounted) await act(async () => root.unmount());
    host.remove();
  }
}

test('Esc during the status check means the microphone never opens', () => fixture(async ({ probe, status }) => {
  let started;
  await act(async () => { started = probe.hook.start(); });
  assert.equal(probe.hook.state, 'starting');
  await act(async () => probe.hook.cancel());
  await act(async () => { status.resolve({ resolved_engine: 'local' }); await started; });
  assert.equal(probe.recorders.length, 0);
  assert.equal(probe.hook.state, 'idle');
}));

test('Esc while the microphone opens releases it instead of recording', () => fixture(async ({ probe, status }) => {
  let started;
  status.resolve({ resolved_engine: 'local' });
  await act(async () => { started = probe.hook.start(); });
  assert.equal(probe.recorders.length, 1);
  await act(async () => probe.hook.cancel());
  await act(async () => { probe.mic.resolve(); await started; });
  assert.equal(probe.recorders[0].released, true);
  assert.equal(probe.hook.state, 'idle');
}));

test('unmounting while the microphone opens leaves no open stream', () => fixture(async ({ probe, status, unmount }) => {
  let started;
  status.resolve({ resolved_engine: 'local' });
  await act(async () => { started = probe.hook.start(); });
  await unmount();
  probe.mic.resolve();
  await started;
  assert.equal(probe.recorders[0].released, true);
}));

test('a recorder that fails half-way is released', () => fixture(async ({ probe, status }) => {
  status.resolve({ resolved_engine: 'local' });
  await act(async () => { const run = probe.hook.start(); probe.mic.reject(new Error('AudioContext failed')); await run; });
  assert.equal(probe.recorders[0].released, true);
  assert.equal(probe.hook.state, 'idle');
  assert.equal(probe.toasts.length, 1);
}));

test('a refused microphone names the settings page of this system', async () => {
  const saved = Object.getOwnPropertyDescriptor(globalThis, 'navigator');
  try {
    for (const [platform, page] of [['Win32', /Settings → Privacy & security → Microphone, let desktop apps/], ['MacIntel', /System Settings → Privacy & Security → Microphone/], ['Win32', /the browser's permissions for this site/]]) {
      window.openprogramDesktop = String(page).includes('browser') ? undefined : {};
      Object.defineProperty(globalThis, 'navigator', { value: { platform }, configurable: true });
      await fixture(async ({ probe, status }) => {
        status.resolve({ resolved_engine: 'local' });
        await act(async () => { const run = probe.hook.start(); probe.mic.reject(new DOMException('denied', 'NotAllowedError')); await run; });
        assert.equal(probe.toasts.length, 1);
        assert.match(probe.toasts[0], page);
      });
    }
  } finally {
    delete window.openprogramDesktop;
    if (saved) Object.defineProperty(globalThis, 'navigator', saved);
    else delete globalThis.navigator;
  }
});

test('releasing hold-to-talk before the microphone opens stops right after it does', () => fixture(async ({ probe, status, wrapperRef }) => {
  const box = document.createElement('div');
  const textarea = document.createElement('textarea');
  box.append(textarea);
  document.body.append(box);
  wrapperRef.current = box;
  // linkedom has no focus model: point activeElement at the textarea.
  Object.defineProperty(document, 'activeElement', { configurable: true, get: () => textarea });
  const fire = (type, init) => {
    const event = new window.Event(type, { bubbles: true, cancelable: true });
    for (const [key, value] of Object.entries(init)) Object.defineProperty(event, key, { value });
    window.dispatchEvent(event);
  };
  try {
    status.resolve({ resolved_engine: 'local' });
    await act(async () => { fire('keydown', { code: 'Space', key: ' ', altKey: true, metaKey: false, ctrlKey: false, repeat: false }); });
    assert.equal(probe.hook.state, 'starting');
    await act(async () => { fire('keyup', { code: 'Space', key: ' ', altKey: true }); });
    await act(async () => { probe.mic.resolve(); await new Promise((r) => setTimeout(r, 0)); });
    assert.equal(probe.recorders[0].stopped, true);
    assert.notEqual(probe.hook.state, 'recording');
  } finally {
    delete document.activeElement;
    box.remove();
  }
}));

const unapproved = { resolved_engine: 'openai', engines: [{ id: 'openai', available: true }],
  cloud_policy: 'ask_before_cloud', cloud_approved_providers: [] };

test('a cloud service that was not allowed is asked about before the microphone opens', async () => {
  for (const allowed of [true, false]) {
    await fixture(async ({ probe, status }) => {
      status.resolve(unapproved);
      let started;
      await act(async () => { started = probe.hook.start(); await new Promise((r) => setTimeout(r, 5)); });
      assert.deepEqual(probe.asked, [['openai']]);
      assert.equal(probe.hook.state, 'idle', 'Esc answers the question');
      assert.equal(probe.recorders.length, 0);
      await act(async () => { probe.consent.resolve(allowed); probe.mic.resolve(); await started; });
      assert.equal(probe.hook.state, allowed ? 'recording' : 'idle');
      assert.equal(probe.recorders.length, allowed ? 1 : 0);
      assert.deepEqual(probe.toasts, []);
    });
  }
});

test('a chat changed during the question starts no recording', () => fixture(async ({ probe, status }) => {
  status.resolve(unapproved);
  let started;
  await act(async () => { started = probe.hook.start(); await new Promise((r) => setTimeout(r, 5)); });
  await act(async () => probe.setOwner('chat-b'));
  await act(async () => { probe.consent.resolve(true); await started; });
  assert.equal(probe.recorders.length, 0);
  assert.equal(probe.hook.state, 'idle');
}));

test('without room for the question it says where to allow the service', () => fixture(async ({ probe, status }) => {
  status.resolve(unapproved);
  await act(async () => { await probe.hook.start(); });
  assert.deepEqual([probe.asked, probe.recorders], [[], []]);
  assert.match(probe.toasts[0], /Nothing was sent to OpenAI without your permission/);
  assert.equal(probe.hook.state, 'idle');
}, { mayAsk: false }));

async function startRecording(probe, status) {
  status.resolve({ resolved_engine: 'local' });
  let started;
  await act(async () => { started = probe.hook.start(); });
  await act(async () => { probe.mic.resolve(); await started; });
  assert.equal(probe.hook.state, 'recording');
  return probe.recorders[0];
}

function jsonReply(body, ok = true) {
  return { ok, json: async () => body };
}

test('finishAndSend stops recording, transcribes tail phrase, and sends in one step', () => fixture(async ({ probe, status }) => {
  await startRecording(probe, status);
  probe.flushPhrase = new Blob(['tail']);
  await act(async () => { probe.hook.finishAndSend('steer'); });
  assert.equal(probe.recorders[0].stopped, true);
  assert.equal(probe.hook.state, 'finishing');
  assert.equal(probe.hook.sending, true);
  assert.equal(probe.transcribeCalls.length, 1);
  assert.deepEqual(probe.sent, []);

  await act(async () => {
    probe.transcribeCalls[0].resolve(jsonReply({ text: 'hello world' }));
    await Promise.resolve();
  });
  assert.equal(probe.hook.state, 'idle');
  assert.equal(probe.hook.sending, false);
  assert.equal(probe.toasts.length, 0);
  assert.deepEqual(probe.sent, [{ text: 'hello world', mode: 'steer', owner: 'chat-a' }]);
}));

test('finishAndSend waits for out-of-order phrases and sends once with queue mode', () => fixture(async ({ probe, status }) => {
  const rec = await startRecording(probe, status);
  await act(async () => { rec.emit(new Blob(['p1'])); });
  probe.flushPhrase = new Blob(['p2']);
  await act(async () => { probe.hook.finishAndSend('queue'); });
  assert.equal(probe.transcribeCalls.length, 2);

  // Tail finishes first; must wait for phrase 1 and preserve order.
  await act(async () => {
    probe.transcribeCalls[1].resolve(jsonReply({ text: 'second phrase' }));
    await Promise.resolve();
  });
  assert.equal(probe.hook.state, 'finishing');
  assert.equal(probe.hook.sending, true);
  assert.deepEqual(probe.sent, []);

  await act(async () => {
    probe.transcribeCalls[0].resolve(jsonReply({ text: 'first phrase' }));
    await Promise.resolve();
  });
  assert.equal(probe.hook.state, 'idle');
  assert.equal(probe.hook.sending, false);
  assert.deepEqual(probe.sent, [{ text: 'first phrase second phrase', mode: 'queue', owner: 'chat-a' }]);
}));

test('finishAndSend sends immediately when nothing is left to transcribe', () => fixture(async ({ probe, status }) => {
  await startRecording(probe, status);
  await act(async () => { probe.hook.finishAndSend('steer'); });
  assert.equal(probe.recorders[0].stopped, true);
  assert.equal(probe.hook.state, 'idle');
  assert.equal(probe.hook.sending, false);
  assert.deepEqual(probe.sent, [{ text: 'existing draft', mode: 'steer', owner: 'chat-a' }]);
}, { initialInput: 'existing draft' }));

test('finishAndSend while already finishing arms auto-send once without double-sending', () => fixture(async ({ probe, status }) => {
  await startRecording(probe, status);
  probe.flushPhrase = new Blob(['tail']);
  await act(async () => { probe.hook.stop(); });
  assert.equal(probe.hook.state, 'finishing');
  assert.equal(probe.hook.sending, false);

  await act(async () => {
    probe.hook.finishAndSend('steer');
    probe.hook.finishAndSend('steer');
  });
  assert.equal(probe.hook.sending, true);

  await act(async () => {
    probe.transcribeCalls[0].resolve(jsonReply({ text: 'final text' }));
    await Promise.resolve();
  });
  assert.deepEqual(probe.sent, [{ text: 'final text', mode: 'steer', owner: 'chat-a' }]);
}));

test('Esc while finishing with auto-send armed cancels send and drops late transcription', () => fixture(async ({ probe, status }) => {
  const rec = await startRecording(probe, status);
  await act(async () => { rec.emit(new Blob(['p1'])); });
  await act(async () => {
    probe.transcribeCalls[0].resolve(jsonReply({ text: 'first' }));
    await Promise.resolve();
  });
  assert.equal(probe.input, 'first');

  probe.flushPhrase = new Blob(['p2']);
  await act(async () => { probe.hook.finishAndSend('steer'); });
  assert.equal(probe.hook.state, 'finishing');
  assert.equal(probe.hook.sending, true);

  await act(async () => { probe.hook.cancel(); });
  assert.equal(probe.hook.state, 'idle');
  assert.equal(probe.hook.sending, false);
  assert.equal(probe.input, '');

  await act(async () => {
    probe.transcribeCalls[1].resolve(jsonReply({ text: 'second' }));
    await Promise.resolve();
  });
  assert.equal(probe.input, '');
  assert.deepEqual(probe.sent, []);
}));

test('switching owner while finishing with auto-send armed cancels send in the new chat', () => fixture(async ({ probe, status }) => {
  await startRecording(probe, status);
  probe.flushPhrase = new Blob(['tail']);
  await act(async () => { probe.hook.finishAndSend('steer'); });
  assert.equal(probe.hook.state, 'finishing');

  await act(async () => { probe.setOwner('chat-b'); });
  assert.equal(probe.hook.state, 'idle');
  assert.equal(probe.hook.sending, false);

  await act(async () => {
    probe.transcribeCalls[0].resolve(jsonReply({ text: 'from chat-a' }));
    await Promise.resolve();
  });
  assert.deepEqual(probe.sent, []);
}));

test('transcription failure after finishAndSend shows error toast and does not auto-send', () => fixture(async ({ probe, status }) => {
  await startRecording(probe, status);
  probe.flushPhrase = new Blob(['tail']);
  await act(async () => { probe.hook.finishAndSend('steer'); });

  await act(async () => {
    probe.transcribeCalls[0].resolve(jsonReply({ error: 'STT down' }, false));
    await Promise.resolve();
  });
  assert.equal(probe.hook.state, 'idle');
  assert.equal(probe.hook.sending, false);
  assert.equal(probe.toasts.length, 1);
  assert.equal(probe.input, 'keep me');
  assert.deepEqual(probe.sent, []);

  // Also check network rejection path.
  probe.mic = deferred();
  const status2 = deferred();
  status2.resolve({ resolved_engine: 'local' });
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (url) => {
    if (String(url).includes('/api/voice/transcribe')) {
      return Promise.reject(new Error('network error'));
    }
    return { json: () => status2.promise };
  };
  try {
    let s2;
    await act(async () => { s2 = probe.hook.start(); });
    await act(async () => { probe.mic.resolve(); await s2; });
    probe.flushPhrase = new Blob(['tail2']);
    await act(async () => { probe.hook.finishAndSend('steer'); await Promise.resolve(); });
    assert.equal(probe.hook.state, 'finishing', 'a Worker that does not answer is asked once more');
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 1700)); });
    assert.equal(probe.hook.state, 'idle');
    assert.equal(probe.toasts.length, 2);
    assert.match(probe.toasts[1], /Worker does not answer/);
    assert.deepEqual(probe.sent, []);
  } finally {
    globalThis.fetch = originalFetch;
  }
}, { initialInput: 'keep me' }));

test('finishAndSend while starting aborts mic startup and sends existing draft', () => fixture(async ({ probe, status }) => {
  let started;
  await act(async () => { started = probe.hook.start(); });
  assert.equal(probe.hook.state, 'starting');

  await act(async () => { probe.hook.finishAndSend('steer'); });
  assert.equal(probe.hook.state, 'idle');
  assert.deepEqual(probe.sent, [{ text: 'typed draft', mode: 'steer', owner: 'chat-a' }]);

  await act(async () => { status.resolve({ resolved_engine: 'local' }); await started; });
  assert.equal(probe.recorders.length, 0);
}, { initialInput: 'typed draft' }));

test('window Enter while recording sends when focus is outside, without hijacking other inputs', () => fixture(async ({ probe, status }) => {
  await startRecording(probe, status);
  const otherInput = document.createElement('input');
  document.body.append(otherInput);
  let activeEl = otherInput;
  Object.defineProperty(document, 'activeElement', { configurable: true, get: () => activeEl });
  const fireEnter = (target = document.body) => {
    const event = new window.Event('keydown', { bubbles: true, cancelable: true });
    Object.defineProperty(event, 'key', { value: 'Enter' });
    Object.defineProperty(event, 'code', { value: 'Enter' });
    Object.defineProperty(event, 'target', { value: target });
    window.dispatchEvent(event);
    return event;
  };
  try {
    // Focused on another <input>: ignored.
    const ev1 = fireEnter(otherInput);
    assert.equal(ev1.defaultPrevented, false);
    assert.equal(probe.hook.state, 'recording');

    // Focused on document.body: stops and sends.
    activeEl = document.body;
    probe.flushPhrase = new Blob(['body-enter']);
    await act(async () => { fireEnter(document.body); });
    assert.equal(probe.recorders[0].stopped, true);
    assert.equal(probe.hook.state, 'finishing');
    await act(async () => {
      probe.transcribeCalls[0].resolve(jsonReply({ text: 'via window enter' }));
      await Promise.resolve();
    });
    assert.deepEqual(probe.sent, [{ text: 'via window enter', mode: 'steer', owner: 'chat-a' }]);
  } finally {
    delete document.activeElement;
    otherInput.remove();
  }
}));

test('an engine without a key is named before anything is recorded', () => fixture(async ({ probe, status }) => {
  status.resolve({ resolved_engine: 'openai', engines: [{ id: 'openai', available: false }] });
  await act(async () => { await probe.hook.start(); });
  assert.equal(probe.recorders.length, 0);
  assert.equal(probe.hook.state, 'idle');
  assert.match(probe.toasts[0], /no API key for OpenAI/);
}));

test('a model that is not here yet is announced, and its progress shown while the words wait', () => fixture(async ({ probe, status }) => {
  status.resolve({ resolved_engine: 'local', engines: [{ id: 'local', available: true, model_ready: false, download_mb: 547, progress: 0.25 }] });
  let started;
  await act(async () => { started = probe.hook.start(); });
  await act(async () => { probe.mic.resolve(); await started; });
  assert.match(probe.toasts[0], /547 MB/);
  probe.flushPhrase = new Blob(['tail']);
  await act(async () => { probe.hook.stop(); });
  assert.equal(probe.hook.modelProgress, 0.25);
  await act(async () => { probe.transcribeCalls[0].resolve(jsonReply({ text: 'late words' })); await Promise.resolve(); });
  assert.equal(probe.input, 'late words');
  assert.equal(probe.hook.modelProgress, null);
}));

test('a microphone that is unplugged ends the recording with the words it has', () => fixture(async ({ probe, status }) => {
  const rec = await startRecording(probe, status);
  probe.flushPhrase = new Blob(['tail']);
  await act(async () => { rec.callbacks.onEnded(); });
  assert.equal(probe.hook.state, 'finishing');
  assert.match(probe.toasts[0], /disconnected/);
  await act(async () => { probe.transcribeCalls[0].resolve(jsonReply({ text: '[BLANK_AUDIO]' })); await Promise.resolve(); });
  assert.equal(probe.input, '', "whisper's word for silence is no text");
  assert.equal(probe.hook.state, 'idle');
}));

test('focusOnStart focuses textareaRef when starting recording', () => fixture(async ({ probe, status, textareaRef }) => {
  let focused = 0;
  textareaRef.current = { selectionStart: 0, focus() { focused += 1; }, setSelectionRange() {} };
  await startRecording(probe, status);
  assert.equal(focused, 1);
}, { focusOnStart: true }));
