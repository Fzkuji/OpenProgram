// The phone list's time: today's time, weekday this week, month+day for
// earlier dates in the same year (never ambiguous bare day numbers), and full
// date from last year on.
import assert from "node:assert/strict";
import { test } from "node:test";

import { installLoader } from "../_support/load.mjs";

installLoader();

const { chatTime } = await import("../../lib/mobile/chat-time.ts");
const { dateText } = await import("../../lib/i18n/format.ts");
const en = (english) => english;
const zh = (_english, chinese) => chinese;

const now = new Date(2026, 11, 17, 15, 0); // Thursday 17 December 2026
const at = (y, m, d) => new Date(y, m, d, 12, 0).getTime();

test("each age gets its own unambiguous label", () => {
  assert.match(chatTime(zh, at(2026, 11, 17), now), /12:00/);
  assert.equal(chatTime(zh, at(2026, 11, 14), now), "周一");
  assert.equal(chatTime(zh, at(2026, 11, 13), now), "12月13日");
  assert.equal(chatTime(zh, at(2026, 10, 30), now), "11月30日");
  assert.equal(chatTime(zh, at(2025, 11, 30), now), "2025年12月30日");
  assert.equal(chatTime(en, at(2026, 11, 13), now), dateText(en, at(2026, 11, 13), "day"));
  assert.equal(chatTime(en, at(2026, 10, 30), now), dateText(en, at(2026, 10, 30), "day"));
  assert.equal(chatTime(en, at(2025, 11, 30), now), dateText(en, at(2025, 11, 30), "date"));
});
