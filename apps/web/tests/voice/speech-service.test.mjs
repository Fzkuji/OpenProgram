// What keeps speech from being written down, and why a service gave nothing, in both languages.
import assert from 'node:assert/strict';
import test from 'node:test';
import { microphoneErrorText } from '../../lib/voice/microphone-error.ts';
import { readerFailureText, recognizerProblem, transcribePhrase } from '../../lib/voice/speech-service.ts';

const en = (text) => text;
const zh = (_text, chinese) => chinese;
const local = (over) => ({ resolved_engine: 'local', engines: [{ id: 'local', available: true, model_ready: false, ...over }] });

test('nothing set up, a missing key and a missing model each name the page that helps', () => {
  assert.equal(recognizerProblem({ resolved_engine: null, engines: [] }, en).href, '/settings/voice');
  const keyless = { resolved_engine: 'groq', engines: [{ id: 'groq', available: false }] };
  assert.match(recognizerProblem(keyless, en).message, /no API key for Groq/);
  assert.match(recognizerProblem(keyless, zh).message, /没有 Groq 的 API key/);
  assert.equal(recognizerProblem(local(), en).href, '/settings/features');
  assert.match(recognizerProblem(local({ progress: 0.4 }), en).message, /still being downloaded \(40%\)/);
  assert.equal(recognizerProblem(local(), en, true), null, 'the input box waits for the model');
  assert.equal(recognizerProblem(local({ model_ready: true }), en), null);
  assert.equal(recognizerProblem({ resolved_engine: 'openai' }, en), null, 'an older Worker names no engines');
});

test("the Worker's reasons are said in the reader's language", async () => {
  const fetched = globalThis.fetch;
  const answer = (body, ok = false) => { globalThis.fetch = async () => ({ ok, status: ok ? 200 : 422, json: async () => body }); };
  try {
    answer({ error: 'Transcription failed (HTTP 401): bad key', code: 'key_refused', service: 'OpenAI' });
    await assert.rejects(transcribePhrase(new Blob(['x']), en), /HTTP 401/);
    await assert.rejects(transcribePhrase(new Blob(['x']), zh), /OpenAI 拒绝了这个 API key/);
    answer({ error: 'Something new', code: '' });
    await assert.rejects(transcribePhrase(new Blob(['x']), zh), /Something new/);
    answer({ text: ' [BLANK_AUDIO] ' }, true);
    assert.equal(await transcribePhrase(new Blob(['x']), en), '');
    answer({ text: ' Hello. ' }, true);
    assert.equal(await transcribePhrase(new Blob(['x']), en), 'Hello.');
  } finally {
    globalThis.fetch = fetched;
  }
  assert.match(readerFailureText({ error: 'No voice service is chosen.', code: 'no_engine' }, '', zh), /没有选择可用的朗读服务/);
});

test('each way a microphone does not open has its own words', () => {
  for (const [name, words] of [['SecurityError', /secure address/], ['NotFoundError', /No microphone was found/],
    ['NotReadableError', /Another program may be using it/], ['NotAllowedError', /permissions for this site/]]) {
    assert.match(microphoneErrorText(new DOMException('raw', name), en), words);
    assert.match(microphoneErrorText(new DOMException('raw', name), zh), /[\u4e00-\u9fff]/);
  }
  assert.match(microphoneErrorText(new Error('odd'), en), /odd/);
});
