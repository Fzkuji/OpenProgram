"use strict";

// Permanent static gate enforcing Desktop & Windows cold-start, hit-test, and
// tab-switching invariants. Fails CI (including windows-desktop x64/arm64) if
// any change reintroduces the patterns that caused multi-second Windows startup
// stalls or dropped/two-click tab switches.

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const repoRoot = path.resolve(__dirname, "..", "..", "..");
const read = (rel) => fs.readFileSync(path.join(repoRoot, ...rel.split("/")), "utf8");

// 1. Windows cold start must never invoke powershell.exe / WinForms synchronously.
{
  const loaderSource = read("apps/desktop/shell/loader.js");
  assert.doesNotMatch(
    loaderSource,
    /powershell\.exe|System\.Windows\.Forms/i,
    "shell/loader.js must check Shift natively via openprogram-launcher.exe (--shift-held), never PowerShell + WinForms",
  );
  assert.match(
    loaderSource,
    /seedDirectory[\s\S]{0,80}openprogram-launcher\.exe/,
    "shell/loader.js must load openprogram-launcher.exe from seedDirectory (never locked identity/)",
  );
  assert.doesNotMatch(
    loaderSource,
    /launcherPath\([^)]*["']win32["']/,
    "shell/loader.js must not probe root/identity/openprogram-launcher.exe for --shift-held",
  );
}

// 2. Startup & recovery probes must use single-connect startup-probe.js rather than
//    chaining 3x serial readLocalJson(HEALTH_URL, {}, 1000) + portListening() loops.
{
  const mainSource = read("apps/desktop/main.js");
  assert.match(
    mainSource,
    /require\("\.\/main\/worker\/startup-probe"\)/,
    "main.js must load ./main/worker/startup-probe",
  );
  assert.match(
    mainSource,
    /const plan = startupProbePlan\(/,
    "resolveStartUrl() must use startupProbePlan() instead of fixed multi-round timeouts",
  );
  assert.match(
    mainSource,
    /const probed = await probeLocalHealth\(HEALTH_URL,\s*plan\.timeoutMs\)/,
    "resolveStartUrl() must perform a single-connect probeLocalHealth() call",
  );
  assert.doesNotMatch(
    mainSource,
    /readLocalJson\(HEALTH_URL,\s*\{\},\s*1000\)[\s\S]{0,160}portListening/,
    "resolveStartUrl() must not chain HTTP timeout + TCP SYN timeout serially on Windows loopback",
  );
  assert.doesNotMatch(
    mainSource,
    /probe\(HEALTH_URL,\s*1000\)[\s\S]{0,120}portListening/,
    "runWindowRecoveryProbe() must use single-connect probeLocalHealth() instead of probe() + portListening()",
  );
}

// 3. Windows titleBarOverlay keeps zoom parity via window:sync-chrome resize IPC.
{
  const windowChromeSource = read("apps/desktop/main/windows/window-chrome.js");
  const preloadSource = read("apps/desktop/main/preload.js");
  assert.match(
    windowChromeSource,
    /function windowsTitleBarOverlay\(/,
    "window-chrome.js must compute zoom-scaled titleBarOverlay geometry",
  );
  assert.match(
    windowChromeSource,
    /if \(platform !== "darwin" && platform !== "win32"\) return;/,
    "registerNativeTitleBarIpc must sync native chrome on both darwin and win32",
  );
  assert.match(
    windowChromeSource,
    /applyNativeTitleBarChrome\(win,\s*platform,\s*getChrome\(\),\s*\{\s*onlyIfChanged:\s*true\s*\}\)/,
    "registerNativeTitleBarIpc must deduplicate repeated resize IPC events",
  );
  assert.match(
    preloadSource,
    /process\.platform === "darwin" \|\| process\.platform === "win32"/,
    "preload.js must forward resize events to window:sync-chrome on Windows as well as macOS",
  );
}

// 4. Tab strip hit-test continuity & zero press-time backdrop-filter stall.
{
  const tabStripCss = read("apps/web/components/center-tabs/strip/tab-strip.module.css");
  assert.match(
    tabStripCss,
    /:global\(html\.is-desktop\) \.tabsFlow\s*\{[^}]*-webkit-app-region:\s*no-drag;/s,
    "tab-strip.module.css must mark desktop .tabsFlow as -webkit-app-region: no-drag to prevent HTCAPTION gaps between tabs",
  );
  const pressedRules = [...tabStripCss.matchAll(/[^\n}]*data-pointer-pressed="true"[^{]*\{[^}]*\}/gs)];
  assert.ok(pressedRules.length > 0, "expected pressed tab style rule");
  for (const [rule] of pressedRules) {
    assert.doesNotMatch(
      rule,
      /backdrop-filter\s*:/,
      "tabs must never apply backdrop-filter on data-pointer-pressed (causes DirectComposition GPU stalls before drag starts)",
    );
  }
}

// 5. Windows caption button clearance & native DWM resize borders.
{
  const chromeCss = read("apps/web/app/styles/base/desktop-chrome.css");
  assert.match(
    chromeCss,
    /\.desktop-windows \.desktop-resize-edge\s*\{\s*display:\s*none;\s*\}/,
    "desktop-chrome.css must hide extra DOM resize strips on .desktop-windows where DWM/titleBarOverlay handles resizing",
  );
  assert.match(
    chromeCss,
    /\.desktop-windows \.desktop-tab-row\s*\{[\s\S]*?padding-right:\s*138px;[\s\S]*?env\(titlebar-area-width/,
    "desktop-chrome.css must keep 138px fallback and adapt .desktop-tab-row right padding to env(titlebar-area-width)",
  );
}

// 6. Unstarted press cancelled by window.blur must not swallow the user's click.
{
  const dragHookSource = read("apps/web/components/center-tabs/tab-actions/use-tab-pointer-drag.ts");
  assert.match(
    dragHookSource,
    /const cancelBlur = \(\) => cancelPointerDrag\(false\);/,
    "use-tab-pointer-drag.ts must pass suppressUnstartedClick=false on window blur cancellation",
  );
  assert.match(
    dragHookSource,
    /if \(drag\.started \|\| suppressUnstartedClick\)\s*\{\s*suppressedClickRef\.current = activationTabId\(drag\.subject\);/,
    "teardownPointerDrag must only suppress clicks when a drag started or pointercancel explicitly requested it",
  );
}

// 7. Never capture GPU snapshots on document.body mutations or every window blur.
{
  const overviewSource = read("apps/web/components/center-tabs/canvas/canvas-overview.tsx");
  assert.doesNotMatch(
    overviewSource,
    /new MutationObserver[\s\S]{0,200}observe\(document\.body\b/,
    "canvas-overview.tsx must never attach a subtree MutationObserver to document.body",
  );
  assert.doesNotMatch(
    overviewSource,
    /window\.addEventListener\(["']blur["']/,
    "canvas-overview.tsx must not trigger captureVisiblePanes() on every window blur",
  );
}

// 8. Windows Authenticode update verification must not run synchronously on the main loop.
{
  const mainSource = read("apps/desktop/main.js");
  assert.match(
    mainSource,
    /verifyWindowsAuthenticodeAsync\(/,
    "main.js must verify Windows update artifacts asynchronously via verifyWindowsAuthenticodeAsync()",
  );
  assert.doesNotMatch(
    mainSource,
    /verifyWindowsAuthenticode\(/,
    "main.js must never call synchronous verifyWindowsAuthenticode() on the Electron main thread",
  );
}

// 9. DesktopWebTabPane must filter document.body mutations and coalesce reports onto rAF.
{
  const webTabPaneSource = read("apps/web/components/center-tabs/browser/pane/desktop-web-tab-pane.tsx");
  assert.doesNotMatch(
    webTabPaneSource,
    /new MutationObserver\(\s*reportAndFollow\s*\)/,
    "DesktopWebTabPane must filter mutations instead of running synchronous layout measurement on every DOM mutation",
  );
  assert.match(
    webTabPaneSource,
    /records\.some\(affects\)\)\s*scheduleReport\(\)/,
    "DesktopWebTabPane body observer must filter via affects() and coalesce onto scheduleReport()",
  );
}

// 10. Web-tab corner masks must compare bounds/visibility without JSON.stringify or duplicate IPC.
{
  const webCornersSource = read("apps/desktop/main/windows/web-corners.js");
  const bridgeStateSource = read("apps/web/lib/desktop/bridge/bridge-state.ts");
  assert.match(
    webCornersSource,
    /!sameBounds\(corner\.bounds,\s*nextBounds\)/,
    "web-corners.js must deduplicate corner view setBounds() calls",
  );
  assert.match(
    webCornersSource,
    /if \(!corner\.visible\)/,
    "web-corners.js must deduplicate corner view setVisible(true) calls",
  );
  assert.doesNotMatch(
    bridgeStateSource,
    /function registerVisibleWebTabBounds[\s\S]{0,400}JSON\.stringify/,
    "bridge-state.ts must compare corner geometry structurally instead of JSON.stringify on every frame",
  );
}

console.log("desktop performance contracts passed");
