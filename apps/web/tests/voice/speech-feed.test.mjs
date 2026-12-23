import assert from 'node:assert/strict';
import test from 'node:test';
import { SpeechFeed } from '../../lib/voice/speech-feed.ts';

/** What is handed over when `markdown` arrives in steps of `size` characters. */
function stream(markdown, size = 1) {
  const feed = new SpeechFeed();
  const said = [];
  for (let end = size; end < markdown.length + size; end += size) {
    const words = feed.take(markdown.slice(0, end), false);
    if (words) said.push(words);
  }
  const rest = feed.take(markdown, true);
  if (rest) said.push(rest);
  return said;
}

test('a sentence is handed over once, when it is complete', () => {
  assert.deepEqual(stream('One two. Three four! Five'), ['One two.', 'Three four!', 'Five']);
  assert.deepEqual(stream('第一句。第二句！最后'), ['第一句。', '第二句！', '最后']);
});

test('a decimal number and a list number do not end a sentence', () => {
  assert.deepEqual(stream('It is 3.5 now. Good'), ['It is 3.5 now.', 'Good']);
  assert.deepEqual(stream('1. First\n2. Second\n'), ['1. First', '2. Second']);
});

test('a code block is never read, open or closed', () => {
  const said = stream('Run this:\n```sh\necho a. b\nrm x. y\n```\nDone.\n');
  assert.deepEqual(said, ['Run this:', 'Done.']);
  assert.deepEqual(stream('Look.\n```py\nx = 1. + 2\n'), ['Look.']);
});

test('a formula over several lines is not read', () => {
  assert.deepEqual(stream('So.\n$$\na = b. c\n$$\nYes.\n'), ['So.', 'Yes.']);
});

test('emphasis, code and links stay whole', () => {
  assert.deepEqual(stream('**Note. Read this.** Then `a. b` and [the. page](https://x.y/z). End'),
    ['Note. Read this.', 'Then a. b and the. page.', 'End']);
});

test('large steps say the same words as small ones', () => {
  const text = 'A first line.\n\n- item one\n- item two. More\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\nThe end.';
  assert.equal(stream(text, 1).join(' ').replace(/\s+/g, ' '), stream(text, 17).join(' ').replace(/\s+/g, ' '));
});
