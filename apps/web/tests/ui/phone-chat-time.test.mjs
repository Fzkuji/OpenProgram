// The phone list's time: weekday this week, the day from last week on, the
// month from last month on, the year from last year on.
import assert from "node:assert/strict";
import { test } from "node:test";

import { installLoader } from "../_support/load.mjs";

installLoader();

const { chatTime } = await import("../../lib/mobile/chat-time.ts");

const now = new Date(2026, 11, 17, 15, 0); // Thursday 17 December 2026
const at = (y, m, d) => new Date(y, m, d, 12, 0).getTime();

test("each age gets its own label", () => {
  assert.match(chatTime(at(2026, 11, 17), "zh", now), /12:00/);
  assert.equal(chatTime(at(2026, 11, 14), "zh", now), "周一");
  assert.equal(chatTime(at(2026, 11, 13), "zh", now), "13日");
  assert.equal(chatTime(at(2026, 10, 30), "zh", now), "11月30日");
  assert.equal(chatTime(at(2025, 11, 30), "zh", now), "2025年12月30日");
  assert.equal(chatTime(at(2026, 11, 13), "en", now), "13");
  assert.equal(chatTime(at(2026, 10, 30), "en", now), "Nov 30");
  assert.equal(chatTime(at(2025, 11, 30), "en", now), "Dec 30, 2025");
});
