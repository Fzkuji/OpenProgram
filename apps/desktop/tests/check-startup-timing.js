// Startup is measured from process start to the main window's first frame,
// logged locally once, kept with the last runs, and never on screen.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { createStartupTiming, FILE_NAME, STEPS } = require("../main/startup-timing");

(async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "op-startup-"));
  try {
    let clock = 0;
    const lines = [];
    let wrote;
    const written = new Promise((resolve) => { wrote = resolve; });
    const timing = createStartupTiming({
      now: () => clock,
      log: (line) => lines.push(line),
      userDataPath: () => dir,
      writeFile: async (file, text) => { await fs.promises.writeFile(file, text); wrote(); },
      clock: () => "2026-11-29T00:00:00.000Z",
    });
    for (const [step, at] of [["main-loading", 40], ["main-loaded", 90], ["app-ready", 150],
      ["services-ready", 210], ["window-created", 260], ["start-url", 900], ["first-load", 1300]]) {
      clock = at;
      timing.mark(step);
    }
    timing.mark("main-loading"); // a step is marked once
    timing.mark("not-a-step");
    assert.deepEqual(lines, [], "nothing is reported before the first frame");
    clock = 1250;
    timing.mark("first-frame");
    await written;
    assert.equal(lines.length, 1);
    assert.match(lines[0], /^\[desktop\] startup ms: main-loading 40, main-loaded 90, .*first-frame 1250, first-load 1300$/);
    const runs = JSON.parse(fs.readFileSync(path.join(dir, FILE_NAME), "utf8"));
    assert.deepEqual(Object.keys(runs[0].steps), STEPS);
    assert.equal(runs[0].steps["main-loading"], 40);

    // Only the last runs are kept.
    fs.writeFileSync(path.join(dir, FILE_NAME), JSON.stringify(Array.from({ length: 30 }, (_v, i) => ({ i }))));
    const again = createStartupTiming({ now: () => 1, log() {}, userDataPath: () => dir,
      writeFile: async (file, text) => { await fs.promises.writeFile(file, text); wrote(); } });
    const second = new Promise((resolve) => { wrote = resolve; });
    again.mark("first-frame");
    again.mark("first-load");
    await second;
    const kept = JSON.parse(fs.readFileSync(path.join(dir, FILE_NAME), "utf8"));
    assert.equal(kept.length, 20);
    assert.equal(kept[0].i, 11);

    // Default writer creates missing userData directory before writing startup-timings.json.
    const nestedDir = path.join(dir, "nested", "userData");
    const nested = createStartupTiming({ now: () => 5, log() {}, userDataPath: () => nestedDir });
    nested.mark("first-frame");
    nested.mark("first-load");
    for (let i = 0; i < 40 && !fs.existsSync(path.join(nestedDir, FILE_NAME)); i += 1) {
      await new Promise((r) => setTimeout(r, 10));
    }
    assert.equal(fs.existsSync(path.join(nestedDir, FILE_NAME)), true);

    // main.js marks every step, on the main window only.
    const main = fs.readFileSync(path.join(__dirname, "..", "main.js"), "utf8");
    for (const step of STEPS) assert.match(main, new RegExp(`startupTiming\\.mark\\("${step}"\\)`), step);
    assert.ok(main.indexOf('startupTiming.mark("main-loading")') < main.indexOf('require("./main/worker/worker-start-url")'),
      "the clock starts before main.js loads its modules");
    console.log("startup timing: first frame measured and kept locally OK");
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
})().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
