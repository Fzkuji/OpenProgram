import assert from 'node:assert/strict';
import test from 'node:test';

import { spokenCommand } from '../../lib/voice/spoken-commands.ts';
import { SpokenRequest, spokenNumber } from '../../lib/voice/spoken-request.ts';

const en = (text) => text;
const zh = (_, text) => text;

function request(fields, more = {}) {
  return new SpokenRequest({
    decision: { id: 'd', kind: 'ask', prompt: 'Which one?', options: ['Red', 'Dark blue', 'Green'], multi: false, allow_custom: false, ...fields },
    ...more,
  });
}
const approval = (fields = {}, more = {}) => request(
  { kind: 'approval', tool: 'bash', args: { command: 'npm test' }, risk_level: 'medium', options: [], ...fields },
  { title: 'Run this command?', subject: 'npm test', ...more });

test('only a whole utterance is a command', () => {
  for (const said of ['Stop.', 'please stop', '停！', '停止。', '停 一下']) assert.equal(spokenCommand(said), 'stop', said);
  assert.equal(spokenCommand('Be quiet.'), 'silence');
  assert.equal(spokenCommand('结束对话。'), 'end');
  for (const said of ['stop using tabs', '停车场在哪', 'do not stop', '', '...']) assert.equal(spokenCommand(said), null, said);
});

test('a choice is named by its number in either language', () => {
  for (const said of ['2', 'Two.', 'number two', 'option 2', 'the second one', 'Second', '2nd', '第二个', '二', '选二', '选项二', '两', '我选第二个。']) {
    assert.equal(spokenNumber(said), 2, said);
  }
  assert.equal(spokenNumber('One.'), 1);
  assert.equal(spokenNumber('the first'), 1);
  for (const said of ['red', 'two of them maybe', '十', 'none']) assert.equal(spokenNumber(said), 0, said);
});

test('a question reads its options and takes one by number or by name', () => {
  assert.equal(request().words(en), 'Which one?\n1: Red.\n2: Dark blue.\n3: Green.\nSay a number.');
  assert.deepEqual(request().hear('The second one.', en), { kind: 'answer', value: 'Dark blue' });
  assert.deepEqual(request().hear('dark blue', en), { kind: 'answer', value: 'Dark blue' });
  assert.deepEqual(request().hear('I think green, please', en), { kind: 'answer', value: 'Green' });
  assert.deepEqual(request().hear('Skip.', en), { kind: 'decline' });
});

test('an option is chosen by its name, not by letters or by a sentence that holds it', () => {
  const heard = (options, said, more = {}) => request({ options, ...more }).hear(said, en);
  const yes = ['Yes', 'No'];
  for (const said of ["I don't know yet", 'not sure', 'nothing', 'yesterday', '不知道']) assert.equal(heard(yes, said).kind, 'say', said);
  for (const said of ['Yes, please.', 'okay, yes']) assert.deepEqual(heard(yes, said), { kind: 'answer', value: 'Yes' }, said);
  assert.deepEqual(heard(yes, 'No, thanks.'), { kind: 'answer', value: 'No' });

  const stores = ['Postgres (recommended)', 'SQLite'];
  for (const said of ['postgres', "I'd like Postgres, please", "Let's go with the Postgres option", '用 Postgres 吧', '那就选Postgres']) {
    assert.deepEqual(heard(stores, said), { kind: 'answer', value: stores[0] }, said);
  }
  for (const said of [
    'not Postgres', "I don't want Postgres", 'anything but SQLite', 'No, Postgres.', '不要用 Postgres', '别用SQLite', '我不想用 Postgres', '用 Postgres 还是 SQLite',
  ]) {
    assert.equal(heard(stores, said).kind, 'say', said);
    assert.deepEqual(heard(stores, said, { allow_custom: true }), { kind: 'answer', value: said }, said);
    assert.equal(heard(stores, said, { multi: true }).kind, 'say', said);
  }
  assert.deepEqual(heard(stores, 'postgres and SQLite', { multi: true }), { kind: 'answer', value: stores });

  // Part of a name does not choose the option that denies it.
  assert.equal(heard(['Do not deploy', 'Ask me later'], 'deploy').kind, 'say');
  assert.equal(heard(['不要部署到生产', '稍后再问'], '部署到生产').kind, 'say');
  assert.deepEqual(heard(['重试', '不重试'], '不重试吧'), { kind: 'answer', value: '不重试' });
  assert.deepEqual(heard(['Phase one (now)', 'Phase two (later)'], 'phase one'), { kind: 'answer', value: 'Phase one (now)' });
});

test('what is no option is asked again, twice at most, and never taken for one', () => {
  const asked = request();
  assert.match(asked.hear('yellow', en).words, /I heard: yellow\. That is none of the options\.[\s\S]*1: Red/);
  assert.equal(asked.hear('number five', en).kind, 'say');
  assert.equal(asked.hear('yellow', en).kind, 'nothing');
  assert.equal(asked.hear('say that again', en).kind, 'say', 'asked for, it is read again');
  assert.deepEqual(asked.hear('red', en), { kind: 'answer', value: 'Red' });
  assert.equal(request().hear('red or green', en).kind, 'say', 'two options are no choice of one');
});

test('own words are an answer only where the question takes them', () => {
  assert.deepEqual(request({ allow_custom: true }).hear('Use the brand color', en), { kind: 'answer', value: 'Use the brand color' });
  assert.equal(request({ allow_custom: true }).hear('number seven', en).kind, 'say');
  assert.deepEqual(request({ options: [], allow_custom: true }).hear('Project Falcon', en), { kind: 'answer', value: 'Project Falcon' });
});

test('several options and several questions become one answer', () => {
  assert.deepEqual(request({ multi: true }).hear('one and three', en), { kind: 'answer', value: ['Red', 'Green'] });
  assert.deepEqual(request({ multi: true }).hear('第一个和第二个', zh), { kind: 'answer', value: ['Red', 'Dark blue'] });
  const many = request({
    kind: 'ask_many', prompt: 'Two things', questions: [
      { prompt: 'Size?', options: ['S', 'L'], multi: false, allow_custom: false, option_descriptions: { S: 'small' } },
      { prompt: 'Name?', options: [], multi: false, allow_custom: true },
    ],
  });
  assert.equal(many.words(en), 'Two things\nQuestion 1 of 2. Size?\n1: S, small.\n2: L.\nSay a number.');
  assert.deepEqual(many.hear('two', en), { kind: 'say', words: 'Question 2 of 2. Name?' });
  assert.deepEqual(many.picks, [{ picked: ['L'], custom: '' }]);
  assert.deepEqual(many.hear('Falcon', en), { kind: 'answer', value: ['L', 'Falcon'] });
});

test('an approval takes the phrase for it and no other consent', () => {
  assert.equal(approval().words(en), 'Run this command?\nnpm test\nSay “allow once” or “deny”.');
  for (const said of ['Allow once.', 'yes, allow it once', '允许一次。']) {
    assert.deepEqual(approval().hear(said, en), { kind: 'answer', value: { answer: 'approve', scope: 'once' } }, said);
  }
  for (const said of ['yes', 'okay', 'sure', 'do it', '好', '可以', '同意', 'never allow once more', 'say allow once or deny']) {
    assert.equal(approval().hear(said, en).kind, 'say', said);
  }
  for (const said of ['No.', 'deny', '拒绝', '不行']) assert.deepEqual(approval().hear(said, en), { kind: 'decline' }, said);
});

test('a confirmation needs its own word as well', () => {
  const confirm = () => request({ kind: 'confirm', prompt: 'Delete it?', options: ['确认', '取消'] });
  assert.deepEqual(confirm().hear('Confirm.', en), { kind: 'answer', value: '确认' });
  assert.deepEqual(confirm().hear('取消', zh), { kind: 'decline' });
  assert.equal(confirm().hear('yes', en).kind, 'say');
});

test('what cannot be judged by ear stays on the screen, where voice can only refuse it', () => {
  for (const one of [
    approval({ risk_level: 'high' }), approval({ args: { command: 'x', _sandbox_escalation: { to: 'host' } } }),
    approval({ tool: 'permissions' }), approval({}, { subject: '' }), approval({}, { subject: 'x'.repeat(281) }),
  ]) {
    assert.equal(one.onScreen, true);
    assert.match(one.words(en), /on the screen/);
    assert.equal(one.hear('allow once', en).kind, 'say');
    assert.deepEqual(one.hear('deny', en), { kind: 'decline' });
  }
  const form = request({ kind: 'form', prompt: 'Your address', schema: {} });
  assert.equal(form.onScreen, true);
  assert.equal(form.hear('Main Street', en).kind, 'say');
  assert.deepEqual(form.hear('跳过', zh), { kind: 'decline' });
});

test('an answer whose delivery is unknown is not given a second time by voice', () => {
  const sent = approval({}, { unconfirmed: true });
  assert.equal(sent.onScreen, true);
  assert.equal(sent.hear('deny', en).kind, 'say');
  assert.equal(sent.hear('allow once', en).kind, 'say');
});

test('a protected form is never filled in by voice: what is said is not repeated and only skipping is taken', () => {
  const form = request({ kind: 'secure_input', prompt: 'Sign in to example.org', options: [], allow_custom: true });
  assert.equal(form.onScreen, true);
  assert.match(form.words(en), /protected form on the screen/);
  assert.match(form.words(zh), /受保护表单/);
  const heard = form.hear('my password is hunter two', en);
  assert.equal(heard.kind, 'say');
  assert.doesNotMatch(heard.words, /hunter/);
  assert.deepEqual(form.hear('skip', en), { kind: 'decline' });
});
