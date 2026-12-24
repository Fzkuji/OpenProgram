// Each Office document opens under a web address of its own
// (host-<random>.office.localhost), and the editor's service worker puts up to
// 70 MB of the editor into that address's cache. The files come from this
// computer, so the cache saves nothing, and no later document uses the address
// again. The pages of OpenProgram itself put nothing there (public/sw.js).
const OFFICE_ORIGIN = /^http:\/\/host-[a-z0-9-]+\.office\.localhost(?::\d+)?$/;

function originOf(url) {
  try {
    return new URL(url).origin;
  } catch (_error) {
    return "";
  }
}

/** Empties these caches now, and those of closed documents whenever another one opens. */
function keepOfficeCachesSmall({ app, session, webContents }) {
  // Addresses opened since the App started whose caches were not removed yet.
  const opened = new Set();

  const shown = () => {
    const origins = new Set();
    for (const contents of webContents.getAllWebContents()) {
      if (contents.isDestroyed() || contents.session !== session) continue;
      for (const frame of contents.mainFrame.framesInSubtree) origins.add(originOf(frame.url));
    }
    return origins;
  };

  const removeClosed = async () => {
    const open = shown();
    const closed = [...opened].filter((one) => !open.has(one));
    if (!closed.length) return;
    // The editor is a frame inside a page of 127.0.0.1, so its storage is kept
    // under both addresses. clearStorageData({ origin }) finds only what a page
    // of that address itself stored. Cache Storage belongs to "cache" here.
    await session.clearData({
      origins: closed, originMatchingMode: "origin-in-all-contexts", dataTypes: ["cache", "serviceWorkers"],
    });
    // After a failure the next document, or the next start, tries it again.
    for (const origin of closed) opened.delete(origin);
  };

  app.on("web-contents-created", (_event, contents) => {
    if (contents.session !== session) return;
    contents.on("did-frame-navigate", (_navigation, url) => {
      const origin = originOf(url);
      if (!OFFICE_ORIGIN.test(origin) || opened.has(origin)) return;
      opened.add(origin);
      void removeClosed().catch(() => {});
    });
  });
  return session.clearStorageData({ storages: ["cachestorage"] }).catch(() => {});
}

module.exports = { keepOfficeCachesSmall };
