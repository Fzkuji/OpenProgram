// How a date, a number and "ago" read: in the language of the page, on a
// computer in any language and in any time zone.
import assert from "node:assert/strict";
import test from "node:test";

const en = (english) => english;
const zh = (_english, chinese) => chinese;

/** The module as a computer in `locale` and `zone` loads it. */
async function on(locale, zone = "Asia/Shanghai") {
  process.env.TZ = zone;
  const own = Intl.DateTimeFormat.prototype.resolvedOptions;
  Intl.DateTimeFormat.prototype.resolvedOptions = function () { return { ...own.call(this), locale }; };
  try { return await import(`../../lib/i18n/format.ts?${locale}${zone}`); } finally { Intl.DateTimeFormat.prototype.resolvedOptions = own; }
}

test("a Chinese page in an English browser is Chinese, and English is the computer's own", async () => {
  const us = await on("en-US");
  const night = new Date(2026, 11, 25, 0, 55);
  assert.deepEqual([us.dateText(zh, night, "time"), us.dateText(zh, night, "day")], ["00:55", "12月25日"]);
  assert.match(us.dateText(en, night, "time"), /^12:55\sAM$/);
  assert.equal(us.dateText(en, night, "day"), "Dec 25");
  const german = await on("de-DE");
  assert.deepEqual([german.dateText(en, night, "time"), german.dateText(en, night, "day")], ["00:55", "25 Dec"]);
});

test("a day without a clock is that day in every time zone", async () => {
  for (const zone of ["America/Los_Angeles", "Asia/Shanghai", "Pacific/Kiritimati"]) {
    const format = await on("en-US", zone);
    assert.equal(format.dateText(zh, "2026-12-25", "date"), "2026年12月25日", zone);
    assert.equal(format.dateText(en, "2026-12", "month"), "December", zone);
    assert.equal(format.dateText(zh, "2026-12-25T01:00:00Z", "time"), format.dateText(zh, Date.UTC(2026, 11, 25, 1), "time"), zone);
  }
});

test("seconds and milliseconds are the same time, and no time is no text", async () => {
  const { agoText, dateText, dayText, untilText } = await on("en-US");
  const at = new Date(2026, 11, 25, 14, 30).getTime();
  assert.equal(dateText(zh, at / 1000, "full"), dateText(zh, at, "full"));
  for (const none of [0, -5, null, undefined, "", "soon", NaN, Infinity]) {
    assert.deepEqual([dateText(en, none, "time"), dayText(en, none), untilText(en, none), agoText(en, none)], ["", "", "", ""]);
  }
});

test("days, the end of a wait and ago", async () => {
  const { agoText, dayText, lastDays, untilText } = await on("en-US");
  const now = new Date(2026, 11, 25, 10, 0);
  const at = (day, hour = 14) => new Date(2026, 11, day, hour, 30);
  assert.deepEqual([25, 24, 20].map((day) => dayText(zh, at(day), now)), ["今天", "昨天", "12月20日"]);
  assert.equal(dayText(zh, new Date(2025, 11, 25), now), "2025年12月25日");
  assert.equal(dayText(en, at(20), now, "long"), "Sunday, December 20, 2026");
  assert.deepEqual([25, 28, 31].map((day) => untilText(zh, at(day), now)), ["14:30", "周一 14:30", "周四 14:30"]);
  assert.equal(untilText(zh, at(28), now, true), "周一");
  assert.equal(untilText(zh, new Date(2027, 0, 1), now), "2027年1月1日");
  const ages = [59, 60, 3599, 3600, 86_399, 86_400, 30 * 86_400, 400 * 86_400].map((seconds) => agoText(en, now.getTime() - seconds * 1000, now));
  assert.deepEqual(ages, ["just now", "1 min ago", "59 min ago", "1 h ago", "23 h ago", "1 d ago", "1 mo ago", "1 y ago"]);
  assert.equal(agoText(zh, at(24), now), "19 小时前");
  assert.deepEqual([lastDays(en, 7), lastDays(zh, 7)], ["Last 7 days", "最近 7 天"]);
});

test("amounts keep their thousands apart", async () => {
  const { countText } = await on("en-US");
  assert.deepEqual([countText(en, 38991.8227), countText(en, 1234.5, "money"), countText(en, 1234.5, "whole"), countText(en, 312_000, "compact"), countText(zh, 312_000, "compact")],
    ["38,991.82", "1,234.50", "1,235", "312K", "31.2万"]);
});
