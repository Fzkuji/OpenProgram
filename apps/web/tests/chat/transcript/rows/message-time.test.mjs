import assert from 'node:assert/strict';
import test from 'node:test';
import { formatMessageTime } from '../../../../lib/chat/transcript/message-time.ts';
import { dateText } from '../../../../lib/i18n/format.ts';

const now = new Date(2026, 9, 19, 16, 30);
const en = (english) => english;
const zh = (_english, chinese) => chinese;
const clock = (date) => dateText(en, date, 'time');

test('a message from today shows only its time', () => {
  const sent = new Date(2026, 9, 19, 9, 5);
  assert.equal(formatMessageTime(en, sent, now), clock(sent));
});

test('an earlier day shows its date before the time', () => {
  const sent = new Date(2026, 9, 16, 21, 39);
  const label = formatMessageTime(en, sent, now);
  assert.ok(label.endsWith(clock(sent)));
  assert.ok(label.startsWith(dateText(en, sent, 'day')));
  assert.ok(!label.includes('2026'));
});

test('another year also shows the year', () => {
  const sent = new Date(2025, 11, 31, 23, 0);
  assert.ok(formatMessageTime(en, sent, now).includes('2025'));
  assert.equal(formatMessageTime(zh, sent, now), '2025年12月31日 23:00');
});
