// How long this App took from process start to its first frame, by step.
//
// Times are milliseconds since the process started (performance.now() in
// the main process). Each step is marked once. When the main window has
// shown its first frame and loaded its first page, one line goes to the
// App's output ("[desktop] startup ...") and the run is kept with the last
// few in <userData>/startup-timings.json, written asynchronously after the
// window is up. Local only, never on screen.
const fs = require("node:fs");
const path = require("node:path");

const FILE_NAME = "startup-timings.json";
const KEEP = 20;
const STEPS = [
  "main-loading", // main.js starts evaluating (after the shell loader)
  "main-loaded", // main.js evaluated: its top-level requires are done
  "app-ready", // Electron is ready; the App registers its services
  "services-ready", // everything the first window needs is registered
  "window-created", // the main BrowserWindow exists (hidden)
  "start-url", // the address the window loads is known
  "first-frame", // ready-to-show: the first frame is painted
  "first-load", // the first page finished loading (the UI or the wait page)
];

function createStartupTiming({
  now = () => performance.now(),
  log = (line) => console.log(line),
  userDataPath = () => null,
  writeFile = async (file, text) => {
    await fs.promises.mkdir(path.dirname(file), { recursive: true });
    await fs.promises.writeFile(file, text);
  },
  readFile = (file) => fs.promises.readFile(file, "utf8"),
  clock = () => new Date().toISOString(),
  platform = process.platform,
} = {}) {
  const marks = new Map();
  let reported = false;

  function mark(step) {
    if (!STEPS.includes(step) || marks.has(step)) return;
    marks.set(step, Math.round(now()));
    if (!reported && marks.has("first-frame") && marks.has("first-load")) {
      reported = true;
      void report();
    }
  }

  function snapshot() {
    return Object.fromEntries(STEPS.filter((step) => marks.has(step)).map((step) => [step, marks.get(step)]));
  }

  async function report() {
    const steps = snapshot();
    log(`[desktop] startup ms: ${Object.entries(steps).map(([step, ms]) => `${step} ${ms}`).join(", ")}`);
    const directory = userDataPath();
    if (!directory) return;
    const file = path.join(directory, FILE_NAME);
    let runs = [];
    try {
      const saved = JSON.parse(await readFile(file));
      if (Array.isArray(saved)) runs = saved.slice(-(KEEP - 1));
    } catch { /* first run or unreadable */ }
    runs.push({ time: clock(), platform, steps });
    try {
      await writeFile(file, JSON.stringify(runs));
    } catch { /* diagnostics never interrupt the App */ }
  }

  return { mark, snapshot, STEPS };
}

module.exports = { createStartupTiming, FILE_NAME, STEPS };
