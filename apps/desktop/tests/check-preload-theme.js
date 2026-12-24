// The OS appearance reaches the first frame with no synchronous IPC: the
// window is created with it, a reloaded page confirms it asynchronously and
// announces a change to the page's subscribers.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { systemDarkArgument, systemPrefersDark } = require("../main/windows/system-appearance");

const preloadSource = fs.readFileSync(path.join(__dirname, "..", "main", "preload.js"), "utf8");

function loadPreload(argv, answer) {
  const listeners = new Map();
  const exposed = {};
  const invoked = [];
  const sandbox = {
    CustomEvent: class {},
    process: { argv: ["electron", ...argv], platform: "linux" },
    window: { addEventListener() {}, dispatchEvent() {} },
    queueMicrotask,
    require(id) {
      if (id !== "electron") return require(id);
      return {
        contextBridge: { exposeInMainWorld: (name, api) => { exposed[name] = api; } },
        webUtils: { getPathForFile: () => "" },
        ipcRenderer: {
          on(channel, listener) { listeners.set(channel, [...(listeners.get(channel) || []), listener]); },
          removeListener() {},
          send() {},
          sendSync() { throw new Error("synchronous IPC"); },
          invoke(...args) { invoked.push(args); return Promise.resolve(answer); },
        },
      };
    },
  };
  vm.createContext(sandbox);
  vm.runInContext(preloadSource, sandbox, { filename: "apps/desktop/main/preload.js" });
  return { api: exposed.openprogramDesktop, listeners, invoked };
}

const settle = () => new Promise((resolve) => setImmediate(resolve));

(async () => {
  assert.equal(systemDarkArgument({ shouldUseDarkColors: true }), "--openprogram-system-dark=1");
  assert.equal(systemDarkArgument({ shouldUseDarkColors: false }), "--openprogram-system-dark=0");
  assert.equal(systemPrefersDark(null), true, "dark when the OS cannot be read, as before");

  // First frame: the value given at creation, read synchronously.
  const light = loadPreload(["--openprogram-system-dark=0"], false);
  assert.equal(light.api.theme.systemDark(), false);
  const heard = [];
  light.api.theme.onSystemChange((dark) => heard.push(dark));
  await settle();
  assert.deepEqual(light.invoked, [["theme:system-dark"]], "confirmed once, asynchronously");
  assert.deepEqual(heard, [], "an unchanged value announces nothing");

  // A page reloaded after the OS changed: corrected and announced.
  const stale = loadPreload(["--openprogram-system-dark=0"], true);
  const staleHeard = [];
  stale.api.theme.onSystemChange((dark) => staleHeard.push(dark));
  assert.equal(stale.api.theme.systemDark(), false);
  await settle();
  assert.equal(stale.api.theme.systemDark(), true);
  assert.deepEqual(staleHeard, [true]);

  // The main process announces later changes.
  for (const listener of stale.listeners.get("theme:system-changed")) listener({}, false);
  assert.equal(stale.api.theme.systemDark(), false);

  // Without the argument (a window that predates it) the page uses its media query until the answer.
  const bare = loadPreload([], true);
  assert.equal(bare.api.theme.systemDark(), undefined);
  await settle();
  assert.equal(bare.api.theme.systemDark(), true);

  // Every window that loads the App's preload is created with the value.
  const root = path.join(__dirname, "..");
  const creators = ["main.js", "main/windows/recording-bar.js", "main/windows/menus.js",
    "main/windows/action-cues.js", "main/windows/control-overlays.js", "main/windows/screenshot.js",
    "main/windows/quick-entry.js", "main/worker/agent-control.js", "main/worker/display-overlays.js"];
  for (const file of creators) {
    const source = fs.readFileSync(path.join(root, file), "utf8");
    const windows = (source.match(/additionalArguments:/g) || []).length;
    const carried = (source.match(/systemDarkArgument\(/g) || []).length
      - (source.includes("function systemDarkArgument") ? 1 : 0);
    assert.ok(windows > 0 && carried >= windows, `${file} creates every preload window with the OS appearance`);
  }
  console.log("preload theme: first frame without synchronous IPC OK");
})().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
