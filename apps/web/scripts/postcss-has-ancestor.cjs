/**
 * Tailwind's `group-has-*` rules, written group first.
 *
 * Tailwind writes a `group-has-[x]:util` utility as
 *
 *     .util:is(:where(.group):has(x) *)
 *
 * — an element with the utility, inside a group that holds `x`. The
 * `:has()` sits in an `:is()` whose subject is `*`, and Chrome cannot
 * narrow that: whenever a node is added or removed it restyles whole
 * subtrees, about 20 ms on a page of two thousand elements, for every DOM
 * change, whether or not such a utility is on screen (the shadcn controls
 * carry several, so the rule is in the sheet everywhere).
 *
 * The same match written as
 *
 *     :where(.group):has(x) .util
 *
 * names its subject by the utility's own class, and Chrome restyles only
 * those elements. `:is()` weighs what its argument weighs, so the rule
 * keeps its weight, and it keeps its place in the sheet: no rule wins or
 * loses against another because of the change.
 *
 * Only an `:is()` in a selector's first compound is moved, and only when
 * its argument is one compound holding `:has()` followed by ` *`: there
 * the group may be any ancestor, which is what a leading compound says.
 */

const OPEN = { "(": ")", "[": "]" };
const COMBINATOR = /[\s>+~]/;

/** Index just past the quoted string that starts at `i`. */
function skipString(text, i) {
  const quote = text[i];
  let j = i + 1;
  while (j < text.length && text[j] !== quote) j += text[j] === "\\" ? 2 : 1;
  return j + 1;
}

/** Index just past the bracketed group that opens at `i`. */
function skipGroup(text, i) {
  const closers = [OPEN[text[i]]];
  let j = i + 1;
  while (j < text.length && closers.length) {
    const c = text[j];
    if (c === "\\") { j += 2; continue; }
    if (c === '"' || c === "'") { j = skipString(text, j); continue; }
    if (c in OPEN) closers.push(OPEN[c]);
    else if (c === closers[closers.length - 1]) closers.pop();
    j += 1;
  }
  return j;
}

/** Calls `visit(i)` at each character outside brackets, strings and escapes;
 *  a `false` from `visit` stops the walk. */
function eachTopLevel(text, visit) {
  let i = 0;
  while (i < text.length) {
    const c = text[i];
    if (c === "\\") { i += 2; continue; }
    if (c === '"' || c === "'") { i = skipString(text, i); continue; }
    if (visit(i) === false) return;
    i = c in OPEN ? skipGroup(text, i) : i + 1;
  }
}

/** For `A *` with `A` one compound that holds `:has()`, returns `A`. */
function groupOfDescendants(argument) {
  const text = argument.trim();
  if (!text.endsWith("*") || !/\s$/.test(text.slice(0, -1))) return null;
  const group = text.slice(0, -1).trimEnd();
  let single = true;
  let holdsHas = false;
  eachTopLevel(group, (i) => {
    if (COMBINATOR.test(group[i]) || group[i] === ",") { single = false; return false; }
    if (group.startsWith(":has(", i)) holdsHas = true;
    return true;
  });
  return single && holdsHas ? group : null;
}

/** One selector of a list, with a leading `:is(group:has(x) *)` moved in
 *  front as `group:has(x) `; any other selector comes back as it was. */
function rewriteSelector(selector) {
  if (!selector.includes(":has(") || !selector.includes(":is(")) return selector;
  const text = selector.trim();
  let compoundEnd = text.length;
  const moves = [];
  eachTopLevel(text, (i) => {
    if (COMBINATOR.test(text[i])) { compoundEnd = i; return false; }
    if (text.startsWith(":is(", i)) {
      const close = skipGroup(text, i + 3);
      const group = groupOfDescendants(text.slice(i + 4, close - 1));
      if (group) moves.push({ start: i, end: close, group });
    }
    return true;
  });
  if (moves.length !== 1) return selector;
  const [{ start, end, group }] = moves;
  const own = text.slice(0, start) + text.slice(end, compoundEnd);
  return `${group} ${own || "*"}${text.slice(compoundEnd)}`;
}

module.exports = () => ({
  postcssPlugin: "openprogram-has-ancestor",
  // After Tailwind's own `Once` has written the utilities.
  OnceExit(root) {
    root.walkRules((rule) => {
      if (!rule.selector.includes(":has(")) return;
      const selectors = rule.selectors;
      const rewritten = selectors.map(rewriteSelector);
      if (rewritten.some((selector, i) => selector !== selectors[i])) rule.selectors = rewritten;
    });
  },
});
module.exports.postcss = true;
module.exports.rewriteSelector = rewriteSelector;
