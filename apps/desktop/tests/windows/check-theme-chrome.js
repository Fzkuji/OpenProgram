const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const themeChrome = require("../../main/windows/theme-chrome");
const { createAppLanguage } = require("../../main/app-language");
const speak = (language) => createAppLanguage({ filePath: "", systemLocale: language });

function checkBackgroundMapUsesRealHexes() {
  assert.equal(themeChrome.backgroundForTheme("beige-dark"), "#191918");
  assert.equal(themeChrome.backgroundForTheme("beige-light"), "#fbfaf8");
  assert.equal(themeChrome.backgroundForTheme("dark"), "#1e1e20");
  assert.equal(themeChrome.backgroundForTheme("light"), "#ffffff");
  assert.equal(themeChrome.backgroundForTheme("aurora"), "#171528");
  assert.equal(themeChrome.backgroundForTheme("aurora-light"), "#fbfaff");
  assert.equal(themeChrome.backgroundForTheme("vivid"), "#18191d");
  assert.equal(themeChrome.backgroundForTheme("vivid-light"), "#fbfcfe");
  assert.equal(themeChrome.backgroundForTheme("custom"), "#1e1e20");
  assert.equal(themeChrome.backgroundForTheme("custom-light"), "#ffffff");
  assert.notEqual(themeChrome.backgroundForTheme("beige-light"), "#141416");
  assert.notEqual(themeChrome.backgroundForTheme("beige-dark"), "#141416");
}

function checkStoredCustomMigratesToNeutral() {
  assert.deepEqual(
    themeChrome.resolveThemePreference("custom", "dark", true),
    { theme: "dark", resolvedMode: "dark" },
  );
  assert.deepEqual(
    themeChrome.resolveThemePreference("custom", "light", false),
    { theme: "light", resolvedMode: "light" },
  );
  assert.equal(themeChrome.resolveThemePreference("custom", "auto", false).theme, "light");
  assert.equal(themeChrome.resolveThemePreference("custom", "auto", true).theme, "dark");
}

function checkSchema3BeigeBecomesNeutral() {
  const old = themeChrome.resolveFromPrefBag({ schema: "3", style: "beige", mode: "light" }, false);
  assert.equal(old.style, "neutral");
  assert.equal(old.theme, "light");
  const picked = themeChrome.resolveFromPrefBag({ schema: "4", style: "beige", mode: "light" }, false);
  assert.equal(picked.theme, "beige-light");
}

function checkSchema3PrefsBeatLegacy() {
  const light = themeChrome.resolveFromPrefBag({
    schema: "4",
    style: "beige",
    mode: "light",
    legacy: "beige-dark",
  }, true);
  assert.equal(light.theme, "beige-light");
  assert.equal(light.backgroundColor, "#fbfaf8");

  const customLight = themeChrome.resolveFromPrefBag({
    schema: "3",
    style: "custom",
    mode: "light",
    legacy: "custom",
  }, true);
  assert.equal(customLight.style, "neutral");
  assert.equal(customLight.theme, "light");
  assert.equal(customLight.backgroundColor, "#ffffff");

  const customDark = themeChrome.resolveFromPrefBag({
    schema: "3",
    style: "custom",
    mode: "dark",
    legacy: "custom",
  }, false);
  assert.equal(customDark.style, "neutral");
  assert.equal(customDark.theme, "dark");
  assert.equal(customDark.backgroundColor, "#1e1e20");
}

function checkLegacyMigration() {
  assert.deepEqual(themeChrome.legacyThemePreference("custom", "2"), {
    style: "neutral",
    mode: "dark",
  });
  assert.deepEqual(themeChrome.legacyThemePreference("custom-light", "2"), {
    style: "neutral",
    mode: "light",
  });
  assert.deepEqual(themeChrome.legacyThemePreference("light", "1"), {
    style: "neutral",
    mode: "light",
  });
  assert.deepEqual(themeChrome.legacyThemePreference("light", "2"), {
    style: "neutral",
    mode: "light",
  });
}

function checkPrefsFileRoundTrip() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "op-theme-chrome-"));
  try {
    const filePath = path.join(dir, themeChrome.PREFS_FILE_NAME);
    themeChrome.writePrefsFile(filePath, {
      style: "beige",
      mode: "light",
      theme: "beige-light",
    });
    const resolved = themeChrome.loadResolvedChrome({
      userDataPath: dir,
      systemDark: true,
      readChromium: () => ({}),
    });
    assert.equal(resolved.theme, "beige-light");
    assert.equal(resolved.backgroundColor, "#fbfaf8");
    assert.equal(resolved.mode, "light");
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

function checkSavedPreferencesWinOverRawChromiumHistory() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "op-theme-ls-"));
  try {
    themeChrome.writePrefsFile(path.join(dir, themeChrome.PREFS_FILE_NAME), {
      style: "neutral",
      mode: "dark",
      theme: "dark",
    });
    const levelDir = path.join(dir, "Local Storage", "leveldb");
    fs.mkdirSync(levelDir, { recursive: true });
    fs.writeFileSync(
      path.join(levelDir, "000003.log"),
      Buffer.from("agentic_theme_mode\x00dark\x00agentic_theme\x00light"),
    );
    const resolved = themeChrome.loadResolvedChrome({
      userDataPath: dir,
      systemDark: true,
    });
    assert.equal(resolved.style, "neutral");
    assert.equal(resolved.mode, "dark");
    assert.equal(resolved.theme, "dark");
    assert.equal(resolved.backgroundColor, "#1e1e20");
    assert.equal(themeChrome.loadResolvedChrome({ userDataPath: dir, systemDark: false,
      readChromium() { throw new Error("valid preferences must not scan raw history"); },
    }).theme, "dark");
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

function checkStartupAutoAndClearedAccent() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "op-theme-auto-"));
  try {
    themeChrome.writePrefsFile(path.join(dir, themeChrome.PREFS_FILE_NAME), {
      style: "neutral", mode: "auto", theme: "dark", accent: null,
    });
    for (const systemDark of [true, false]) {
      const resolved = themeChrome.loadResolvedChrome({ userDataPath: dir, systemDark,
        readChromium: () => ({ style: "beige", mode: "light", accent: "#123456" }),
      });
      assert.equal(resolved.theme, systemDark ? "dark" : "light");
      assert.equal(resolved.mode, "auto");
      assert.equal(resolved.accentColor, null);
    }
    for (const content of [null, "{broken", JSON.stringify({ agentic_theme_style: "neutral", agentic_theme_mode: "invalid" })]) {
      const file = path.join(dir, themeChrome.PREFS_FILE_NAME);
      if (content === null) fs.rmSync(file); else fs.writeFileSync(file, content);
      const resolved = themeChrome.loadResolvedChrome({ userDataPath: dir, systemDark: true,
        readChromium: () => ({ schema: "3", style: "neutral", mode: "light" }),
      });
      assert.equal(resolved.theme, "light", "missing or invalid cache preserves migration");
    }
  } finally { fs.rmSync(dir, { recursive: true, force: true }); }
}

function checkLegacyKeyDoesNotEatStyleSuffix() {
  const buffer = Buffer.from(
    "agentic_theme_style\x00beige\x00agentic_theme_mode\x00auto\x00agentic_theme\x00beige-dark",
  );
  assert.equal(
    themeChrome.extractPrefFromBuffer(buffer, "agentic_theme", [...themeChrome.THEME_IDS, "auto"]),
    "beige-dark",
  );
  assert.equal(
    themeChrome.extractPrefFromBuffer(buffer, "agentic_theme_style", themeChrome.THEME_STYLES),
    "beige",
  );
}

function checkErrorPageAndListingUseThemeSurface() {
  const chrome = themeChrome.chromeForTheme("beige-light");
  const html = themeChrome.buildErrorPageHtml(chrome, "openprogram worker start");
  assert.match(html, /background:#fbfaf8/);
  assert.doesNotMatch(html, /#141416/);
  const url = themeChrome.buildErrorPageUrl(chrome, "openprogram worker start");
  assert.equal(themeChrome.isErrorPageUrl(url), true);
  assert.equal(themeChrome.waitPagePhase(url), "waiting");
  // A starting backend shows the App's background and nothing on top.
  assert.doesNotMatch(html, /<h2>|<p>|<pre/);
  // Restarting to update, it shows the picture of the UI the window had.
  const picture = "data:image/jpeg;base64,/9j/AAAA";
  const pictured = themeChrome.buildErrorPageHtml(chrome, "", "waiting", { snapshot: picture });
  assert.match(pictured, /<img alt="" src="data:image\/jpeg;base64,\/9j\/AAAA"/);
  assert.match(pictured, /op-snap-fade/, "update snapshot must fade out if startup stalls");
  assert.equal(themeChrome.waitPagePhase(themeChrome.buildErrorPageUrl(chrome, "", "waiting", { snapshot: picture })), "waiting");
  assert.doesNotMatch(themeChrome.buildErrorPageHtml(chrome, "", "waiting", { snapshot: "javascript:alert(1)" }), /<img/);
  assert.doesNotMatch(themeChrome.buildErrorPageHtml(chrome, "", "updating", { snapshot: picture }), /<img/);
  assert.equal(themeChrome.isErrorPageUrl("http://127.0.0.1:18100/chat"), false);
  assert.equal(themeChrome.waitPagePhase("http://127.0.0.1:18100/chat"), null);
  // While an installer replaces the App the page says so and shows no
  // command: the user cannot start the backend by hand meanwhile.
  const updating = themeChrome.buildErrorPageHtml(chrome, "openprogram worker start", "updating");
  assert.match(updating, /Updating OpenProgram/);
  assert.doesNotMatch(updating, /openprogram worker start/);
  assert.match(updating, new RegExp(`background:${chrome.bg}`));
  const updatingUrl = themeChrome.buildErrorPageUrl(chrome, "openprogram worker start", "updating");
  assert.equal(themeChrome.waitPagePhase(updatingUrl), "updating");
  assert.equal(themeChrome.isErrorPageUrl(updatingUrl), true);
  // A live worker that stays silent: the page says so and offers the restart.
  for (const [language, label] of [["en", "Restart background process"], ["zh", "重启后台进程"]]) {
    speak(language);
    const silentUrl = themeChrome.buildErrorPageUrl(chrome, "", "silent");
    assert.equal(themeChrome.waitPagePhase(silentUrl), "silent");
    assert.match(decodeURIComponent(silentUrl), new RegExp(`restartWorker\\(\\)[^]*>${label}</button>`));
  }
  // A worker that restores a backup: the page says so and offers no restart, which would reverse it.
  for (const [language, title] of [["en", "Restoring the backup"], ["zh", "正在恢复备份"]]) {
    speak(language);
    const restoring = themeChrome.buildErrorPageUrl(chrome, "", "restoring");
    assert.equal(themeChrome.waitPagePhase(restoring), "restoring");
    assert.match(decodeURIComponent(restoring), new RegExp(title));
    assert.doesNotMatch(decodeURIComponent(restoring), /<button/);
  }
  speak("en");
  assert.doesNotMatch(html, /<button/, "an ordinary start shows no button");
  // A page built before the marker existed is still the waiting page.
  const legacy = "data:text/html;charset=utf-8," + encodeURIComponent("<h2>Waiting for backend to start...</h2>");
  assert.equal(themeChrome.waitPagePhase(legacy), "waiting");
  const css = themeChrome.directoryListingCss(chrome);
  assert.match(css, /background: #fbfaf8/);
  assert.doesNotMatch(css, /prefers-color-scheme/);
  assert.doesNotMatch(css, /#141416/);
}

function checkAccentOverrideChangesLinkNotBackground() {
  const overridden = themeChrome.resolveFromPrefBag({
    schema: "4",
    style: "beige",
    mode: "dark",
    legacy: "beige-dark",
    accent: "#2563eb",
  }, true);
  assert.equal(overridden.backgroundColor, "#191918");
  assert.equal(overridden.chrome.bg, "#191918");
  assert.equal(overridden.chrome.link, "#2563eb");
  assert.equal(overridden.accentColor, "#2563eb");

  const defaults = themeChrome.resolveFromPrefBag({
    schema: "4",
    style: "beige",
    mode: "dark",
    legacy: "beige-dark",
  }, true);
  assert.equal(defaults.chrome.link, "#d97757");
  assert.equal(defaults.backgroundColor, "#191918");

  const listing = themeChrome.directoryListingCss(overridden.chrome);
  assert.match(listing, /color: #2563eb/);
  const error = themeChrome.buildErrorPageHtml(overridden.chrome, "openprogram worker start");
  assert.match(error, /background:#191918/);
}

function checkColorToHex() {
  assert.equal(themeChrome.colorToHex("#faf9f5"), "#faf9f5");
  assert.equal(themeChrome.colorToHex("#ABC"), "#aabbcc");
  assert.equal(themeChrome.colorToHex("rgb(250, 249, 245)"), "#faf9f5");
  assert.equal(themeChrome.colorToHex("not-a-color"), null);
}

checkBackgroundMapUsesRealHexes();
checkStoredCustomMigratesToNeutral();
checkSchema3BeigeBecomesNeutral();
checkSchema3PrefsBeatLegacy();
checkLegacyMigration();
checkPrefsFileRoundTrip();
checkSavedPreferencesWinOverRawChromiumHistory();
checkStartupAutoAndClearedAccent();
checkLegacyKeyDoesNotEatStyleSuffix();
checkErrorPageAndListingUseThemeSurface();
checkAccentOverrideChangesLinkNotBackground();
checkColorToHex();

console.log("theme chrome checks passed");
