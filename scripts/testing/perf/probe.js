// Installed before any page script (Playwright add_init_script). Counts what
// the interaction scenarios gate on; scripts/testing/perf/scenarios.py reads
// and resets window.__opPerf around each action.
(() => {
  const perf = (window.__opPerf = window.__opPerf || {});
  perf.renders = perf.renders || {};
  perf.parts = {};
  perf.commits = 0;
  perf.storage = { writes: 0, bytes: 0 };
  // Which keys were written, so a step over its storage budget names them.
  perf.storageKeys = [];
  perf.longTasks = [];

  // localStorage writes: count and bytes (key + value, UTF-16 units).
  const setItem = Storage.prototype.setItem;
  Storage.prototype.setItem = function (key, value) {
    if (this === window.localStorage) {
      perf.storage.writes += 1;
      perf.storage.bytes += String(key).length + String(value).length;
      if (perf.storageKeys.length < 500) perf.storageKeys.push(String(key));
    }
    return setItem.call(this, key, value);
  };

  try {
    new PerformanceObserver((list) => {
      for (const entry of list.getEntries()) perf.longTasks.push(Math.round(entry.duration));
    }).observe({ type: "longtask", buffered: true });
  } catch {
    // no long task timing in this browser
  }

  // Component renders per shell part, read from React's commit hook (the one
  // React DevTools uses). A part is the subtree under a <Profiler id> that
  // lib/perf/profiled.tsx places in the profiling build. Only fibers this
  // commit processed are visited: a subtree whose child list was not cloned
  // did not render.
  const COMPONENT_TAGS = new Set([0, 1, 11, 15]); // function, class, forwardRef, simple memo
  const PROFILER_TAG = 12;
  const PERFORMED_WORK = 1;
  function walk(root) {
    const touched = new Set();
    const current = root.current;
    const stack = [current, current.alternate, null];
    while (stack.length) {
      const part0 = stack.pop();
      const prev = stack.pop();
      const fiber = stack.pop();
      let part = part0;
      if (fiber.tag === PROFILER_TAG && fiber.memoizedProps && typeof fiber.memoizedProps.id === "string") {
        part = fiber.memoizedProps.id;
      }
      if (part && COMPONENT_TAGS.has(fiber.tag) && (prev === null || (fiber.flags & PERFORMED_WORK))) {
        const entry = (perf.parts[part] = perf.parts[part] || { commits: 0, components: 0 });
        entry.components += 1;
        if (perf.names) {
          // Asked for where the code keeps its names (apps/web/tests/perf/shell.mjs).
          const type = fiber.type?.type ?? fiber.type?.render ?? fiber.type;
          const name = `${part}: ${type?.displayName || type?.name || "(unnamed)"}`;
          perf.names[name] = (perf.names[name] || 0) + 1;
        }
        touched.add(part);
      }
      if (prev !== null && fiber.child === prev.child) continue;
      for (let child = fiber.child; child; child = child.sibling) stack.push(child, child.alternate, part);
    }
    for (const part of touched) perf.parts[part].commits += 1;
  }

  window.__REACT_DEVTOOLS_GLOBAL_HOOK__ = {
    renderers: new Map(),
    supportsFiber: true,
    isDisabled: false,
    inject(renderer) {
      const id = this.renderers.size + 1;
      this.renderers.set(id, renderer);
      return id;
    },
    checkDCE() {},
    onScheduleFiberRoot() {},
    onCommitFiberUnmount() {},
    onPostCommitFiberRoot() {},
    onCommitFiberRoot(_id, root) {
      // React 19's hydrateRoot invokes onCommitFiberRoot on scheduler ticks
      // while chunks are still arriving before any child fiber exists.
      if (!root?.current?.child) return;
      perf.commits += 1;
      try {
        walk(root);
      } catch (error) {
        perf.walkError = String(error);
      }
    },
  };
})();
