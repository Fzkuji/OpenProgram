() => {
  // How long ago the page last changed, in ms, and how many times it did; null until its document is read
  // and its deferred scripts, which draw many pages, have run. The observer starts with the first question and ends itself once nobody has asked for
  // two seconds.
  const key = "__openprogramQuiet", now = performance.now();
  let seen = globalThis[key];
  if (!seen) {
    seen = {changed: now, asked: now, changes: 0};
    Object.defineProperty(globalThis, key, {value: seen, configurable: true});
    // The agent's cursor (tabs.py) is drawn in the page and is no change of it.
    const cursor = (node) => node.hasAttribute?.("data-openprogram-agent-cursor");
    const observer = new MutationObserver((records) => {
      if (records.every((record) => record.type === "childList" && [...record.addedNodes, ...record.removedNodes].every(cursor))) return;
      seen.changed = performance.now();
      seen.changes += 1;
      if (seen.changed - seen.asked < 2000) return;
      observer.disconnect();
      delete globalThis[key];
    });
    observer.observe(document, {subtree: true, childList: true, attributes: true, characterData: true});
  }
  seen.asked = now;
  const read = document.readyState === "complete" || performance.timing.domContentLoadedEventEnd > 0;
  return {quiet: read ? now - seen.changed : null, changes: seen.changes};
}
