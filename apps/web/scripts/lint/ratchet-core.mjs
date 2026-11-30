/**
 * The ratchet's arithmetic, apart from ESLint and git so tests can drive it.
 *
 * A baseline is `{ rule: { path: count } }`: how many error-level
 * violations of each rule each file had when the rule was turned on. A
 * file's count may only fall. A count above its entry (or a file or rule
 * with no entry) fails; a count below it is reported so the entry is
 * lowered, which `--lower` does. Raising an entry means editing the file,
 * and `raises()` lists every such edit from history.
 */

/** Error-level counts from ESLint results, keyed like the baseline. */
export function countViolations(results, relativePath) {
  const counts = {};
  for (const result of results) {
    const path = relativePath(result.filePath);
    for (const message of result.messages) {
      if (message.severity !== 2 || !message.ruleId) continue;
      const byPath = (counts[message.ruleId] ??= {});
      byPath[path] = (byPath[path] ?? 0) + 1;
    }
  }
  return counts;
}

function rulesOf(...tables) {
  return [...new Set(tables.flatMap((table) => Object.keys(table)))].sort();
}

/** Every (rule, path) in `scope` whose count differs from what the baseline allows. */
export function compare(counts, baseline, scope) {
  const raised = [];
  const lowered = [];
  const paths = [...new Set(scope)].sort();
  for (const rule of rulesOf(counts, baseline)) {
    for (const path of paths) {
      const count = counts[rule]?.[path] ?? 0;
      const allowed = baseline[rule]?.[path] ?? 0;
      if (count > allowed) raised.push({ rule, path, count, allowed });
      else if (count < allowed) lowered.push({ rule, path, count, allowed });
    }
  }
  return { raised, lowered };
}

/** The baseline with every entry in `scope` lowered to its count; never raised. */
export function lower(baseline, counts, scope) {
  const inScope = new Set(scope);
  const next = {};
  for (const rule of rulesOf(baseline)) {
    for (const [path, allowed] of Object.entries(baseline[rule])) {
      const value = inScope.has(path) ? Math.min(allowed, counts[rule]?.[path] ?? 0) : allowed;
      if (value > 0) (next[rule] ??= {})[path] = value;
    }
  }
  return sortBaseline(next);
}

/** Keys sorted so the file diffs line by line. */
export function sortBaseline(baseline) {
  const sorted = {};
  for (const rule of Object.keys(baseline).sort()) {
    const paths = Object.keys(baseline[rule]).sort();
    if (!paths.length) continue;
    sorted[rule] = Object.fromEntries(paths.map((path) => [path, baseline[rule][path]]));
  }
  return sorted;
}

/** Entries that grew, or appeared, from `before` to `after`. */
export function raises(before, after) {
  const found = [];
  for (const rule of rulesOf(after)) {
    for (const [path, count] of Object.entries(after[rule])) {
      const was = before?.[rule]?.[path] ?? 0;
      if (count > was) found.push({ rule, path, was, count });
    }
  }
  return found;
}

export function formatBaseline(baseline) {
  return `${JSON.stringify(sortBaseline(baseline), null, 2)}\n`;
}
