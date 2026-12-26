"use strict";
// The taskbar button: progress, the count of waiting chats and the flash.
const assert = require("node:assert/strict");
const { createAppLanguage } = require("../../main/app-language");
const { BADGE_SIZE, badgeBitmap, badgeText, createTaskbar } = require("../../main/windows/taskbar");

function window_(focused = false) {
  const handlers = {};
  return {
    calls: [],
    on(event, fn) { handlers[event] = fn; },
    emit(event) { handlers[event](); },
    isDestroyed: () => false,
    isFocused: () => focused,
    setProgressBar(value) { this.calls.push(["progress", value]); },
    setOverlayIcon(image, spoken) { this.calls.push(["badge", image, spoken]); },
    flashFrame(on) { this.calls.push(["flash", on]); },
  };
}

const nativeImage = { createFromBitmap: (pixels, size) => ({ bytes: pixels.length, size }) };
assert.equal(createTaskbar({ nativeImage, appWindows: () => [], platform: "darwin" }), null);
assert.equal(createTaskbar({ nativeImage, appWindows: () => [], platform: "linux" }), null);

const main = window_();
const helper = window_();
const taskbar = createTaskbar({ nativeImage, appWindows: () => [main], platform: "win32" });
taskbar.adopt(main);
taskbar.adopt(helper);
helper.emit("show");
assert.deepEqual(helper.calls, [], "a helper window has no taskbar button");

taskbar.setBusy(true);
assert.deepEqual(main.calls[0], ["progress", 2], "a bar without an amount");
main.calls.length = 0;
taskbar.setBusy(true);
assert.deepEqual(main.calls, [], "the same state is not set again");
taskbar.setWaiting(3);
const badge = main.calls.find(([name]) => name === "badge");
assert.equal(badge[1].bytes, BADGE_SIZE * BADGE_SIZE * 4);
assert.equal(badge[2], "3 waiting for you");
main.calls.length = 0;
createAppLanguage({ filePath: "", systemLocale: "zh" });
main.emit("show");
assert.deepEqual(main.calls.map(([name]) => name), ["progress", "badge"], "a window shown later gets the state");
assert.equal(main.calls[1][2], "3 个对话需要处理");
main.calls.length = 0;
taskbar.setWaiting(0);
taskbar.setBusy(false);
assert.deepEqual(main.calls.at(-1), ["badge", null, ""]);
assert.deepEqual(main.calls.at(-2), ["progress", -1]);

main.calls.length = 0;
taskbar.flash(main);
main.emit("focus");
assert.deepEqual(main.calls, [["flash", true], ["flash", false]]);
const front = window_(true);
taskbar.flash(front);
taskbar.flash(undefined);
assert.deepEqual(front.calls, [], "the window in front does not flash");

assert.deepEqual([1, 9, 10, 250].map(badgeText), ["1", "9", "9+", "9+"]);
for (let count = 1; count <= 10; count += 1) {
  const pixels = badgeBitmap(count);
  assert.equal(pixels[3], 0, "the corners are transparent");
  let white = 0;
  for (let at = 0; at < pixels.length; at += 4) if (pixels[at] === 255 && pixels[at + 3] === 255) white += 1;
  assert.ok(white > 50, `${count} is drawn`);
}
console.log("taskbar checks passed");
