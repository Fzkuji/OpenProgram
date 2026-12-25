/** An IndexedDB with what the draft store asks of it. A transaction that is aborted leaves no trace. */
export function fakeDatabase(rows = {}) {
  const stores = Object.fromEntries(Object.entries(rows).map(([name, held]) => [name, new Map(held.map((row) => [row.key, row]))]));
  const answer = (result) => { const request = { result }; queueMicrotask(() => request.onsuccess?.()); return request; };
  const db = { failing: false, transaction() {
    const changes = [];
    let aborted = false;
    const tx = { abort() { aborted = true; }, objectStore(name) {
      const held = stores[name] ??= new Map();
      const change = (run) => { changes.push(run); return answer(undefined); };
      return { get: (key) => answer(held.get(key)), getAll: () => answer([...held.values()]), getAllKeys: () => answer([...held.keys()]),
        put: (row) => change(() => held.set(row.key, structuredClone(row))), delete: (key) => change(() => held.delete(key)),
        clear: () => change(() => held.clear()) };
    } };
    setTimeout(() => {
      if (aborted || (db.failing && changes.length)) { tx.onabort?.(); return; }
      for (const run of changes) run();
      tx.oncomplete?.();
    });
    return tx;
  } };
  return { stores, db, open: () => answer(db) };
}
