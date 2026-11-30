// The OS appearance handed to a page at window creation, so the App's
// preload (main/preload.js) answers theme.systemDark() for the first frame
// without a synchronous IPC. Later changes arrive as theme:system-changed.

/** True when the OS asks for dark colors; dark when it cannot be read. */
function systemPrefersDark(nativeTheme = electronNativeTheme()) {
  try {
    return nativeTheme ? nativeTheme.shouldUseDarkColors !== false : true;
  } catch {
    return true;
  }
}

function electronNativeTheme() {
  try {
    return require("electron").nativeTheme || null;
  } catch {
    return null;
  }
}

/** The preload argument carrying the OS appearance right now. */
function systemDarkArgument(nativeTheme) {
  return `--openprogram-system-dark=${systemPrefersDark(nativeTheme) ? "1" : "0"}`;
}

module.exports = { systemPrefersDark, systemDarkArgument };
