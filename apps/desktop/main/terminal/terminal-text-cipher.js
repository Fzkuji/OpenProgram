"use strict";
// Encrypts the terminal text the App keeps, on Windows only. There Electron's
// safeStorage uses a key that Windows protects with the user's sign-in (DPAPI),
// and asks for nothing. On macOS it would need an item in the user's keychain
// and on Linux the desktop's password store, which the App never opens
// (main.js, `use-mock-keychain`); the files there are readable by the user only.

/** `{ encrypt, decrypt }`, or null where the text is kept as it is. `storage`
 * answers only after the App is ready, so it is asked at the first use. */
function createTextCipher({ storage, platform = process.platform }) {
  if (platform !== "win32" || !storage) return null;
  const available = () => { try { return storage.isEncryptionAvailable(); } catch { return false; } };
  return {
    /** Base64, or null where Windows offers no key. */
    encrypt: (text) => (available() ? storage.encryptString(text).toString("base64") : null),
    decrypt: (data) => storage.decryptString(Buffer.from(data, "base64")),
  };
}

module.exports = { createTextCipher };
