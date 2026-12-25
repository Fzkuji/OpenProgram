// How a request that waits is worded for a voice conversation: an approval
// names what would run, and one that cannot be named is left to the screen.
import assert from 'node:assert/strict';
import test from 'node:test';
import { installLoader } from '../_support/load.mjs';

installLoader();
const { requestInfo } = await import('../../components/chat/composer/voice/request-info.ts');
const { SpokenRequest } = await import('../../lib/voice/spoken-request.ts');
const en = (text) => text;
const approval = (tool, args, over = {}) => ({
  id: 'q', kind: 'approval', prompt: tool === 'bash' ? 'Run this command?' : `Run ${tool}?`, promptZh: `允许执行 ${tool}？`, options: [], risk_level: 'medium', tool, args, ...over });
const spoken = (q, unconfirmed = false) => new SpokenRequest(requestInfo(q, unconfirmed, en));

test('a command is said as it is, and an operation by what it works on', () => {
  assert.equal(spoken(approval('bash', { command: 'npm test', timeout: 5 })).words(en),
    'Run this command?\nnpm test\nSay “allow once” or “deny”.');
  assert.equal(spoken(approval('edit', { file_path: 'src/a.ts', old_string: 'x'.repeat(300), new_string: 'y' })).words(en),
    'Run edit?\nsrc/a.ts\nThe details are on the screen.\nSay “allow once” or “deny”.');
  assert.match(spoken(approval('web_fetch', { url: 'https://a.test' }, { reason: 'You ask about this website.', askedBy: 'Reviewer' })).words(en),
    /^Reviewer asks: Run web_fetch\?\nhttps:\/\/a\.test\nYou ask about this website\./);
});

test('what has no name, is critical or leaves the sandbox is decided on the screen', () => {
  for (const q of [
    approval('computer_use', { steps: [{ action: 'click' }] }),
    approval('bash', { command: 'x'.repeat(400) }),
    approval('bash', { command: 'npm test' }, { risk_level: 'high' }),
    approval('bash', { command: 'npm test', _sandbox_escalation: { from: 'a', to: 'b' } }),
  ]) assert.equal(spoken(q).onScreen, true);
  assert.equal(spoken(approval('bash', { command: 'npm test' }), true).onScreen, true);
  assert.equal(spoken({ id: 'q', kind: 'ask', prompt: 'Which?', options: ['a', 'b'], multi: false, allow_custom: false }).onScreen, false);
});
