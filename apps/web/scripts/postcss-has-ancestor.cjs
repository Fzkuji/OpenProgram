/**
 * `:has()` rules that cost nothing on a page that does not use them.
 *
 * Chrome keeps one invalidation set for every `:has()` outside a subject,
 * whatever the rules are about: when a node is added or removed under an
 * element that any such rule looks into, all that any of them can style is
 * restyled below it. So one rule on the chat column, and one in Settings
 * that styles "a radio", made every streamed word restyle each row of the
 * conversation (17 ms a word at 300 turns). Two parts here keep that out:
 * Tailwind's form is rewritten, and the forms that cannot be are refused
 * (`costlyHas`), which fails the build with the rule and its fix.
 *
 * 1. Tailwind's `group-*` rules (`group-has-*`, `group-hover:*`, `group-focus-*`,
 *    `group-active:*`, `group-data-*`), written group first.
 *
 * Tailwind writes a `group-has-[x]:util` or `group-hover:util` utility as
 *
 *     .util:is(:where(.group):has(x) *)
 *     .util:is(:where(.group):hover *)
 *
 * — an element with the utility, inside a matching group. Because the subject
 * inside `:is()` is `*`, Chrome marks the global invalidation set for `:has()`,
 * `:hover`, `:focus-visible`, `:active`, and `data-*` as whole-subtree-invalid:
 * every DOM insertion, pointer hover across `#chatArea`, or sidebar toggle
 * restyles whole subtrees (2,500–3,900 elements, 18–53 ms traced), even when no
 * such utility is on screen.
 *
 * The same match written as
 *
 *     :where(.group):has(x) .util
 *     :where(.group):hover .util
 *
 * names its subject by the utility's own class, so Chrome narrows invalidation
 * to those elements alone. `:is()` weighs what its argument weighs, so the rule
 * keeps the exact same specificity and sheet order.
 *
 * Only an `:is()` in a selector's first compound is moved, and only when its
 * argument is one compound holding `:has()` or Tailwind's `:where(.group...)`
 * wrapper followed by ` *`. When a selector combines a `:has()` group with
 * another group modifier, only the `:has()` group is hoisted so sibling
 * ancestor order remains unconstrained.
 *
 * 2. What is refused, in the app's own sheets and in Tailwind's utilities:
 *
 *  - a subject named by no class or id, as in `.field:has(> p) > [role=radio]`:
 *    every element with a role is restyled, wherever it is;
 *  - a `:has()` on a compound that names nothing, as in `.box :has(> input)`:
 *    it is asked of every element of the page;
 *  - a `:has()` that looks for `*`: every insertion asks it again;
 *  - a `:has()` inside an `:is()`, `:where()` or `:not()` that goes on to
 *    another element, which the rewrite above could not take out;
 *  - a `:has()` on an element around the transcript that looks past its
 *    children: each streamed word is under it.
 *
 * The way out is the same for all: the component that knows the state says
 * it with an attribute on the element the rule starts from.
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

/** For `A *` with `A` one compound that holds `:has()` or Tailwind's
 *  `:where(.group...)` ancestor wrapper, returns `{ group, has }`. */
function groupOfDescendants(argument) {
  const text = argument.trim();
  if (!text.endsWith("*") || !/\s$/.test(text.slice(0, -1))) return null;
  const group = text.slice(0, -1).trimEnd();
  let single = true;
  let holdsHas = false;
  let holdsGroup = false;
  eachTopLevel(group, (i) => {
    if (COMBINATOR.test(group[i]) || group[i] === ",") { single = false; return false; }
    if (group.startsWith(":has(", i)) holdsHas = true;
    if (group.startsWith(":where(.group", i)) {
      const next = group[i + 13];
      if (next === ")" || next === "\\") holdsGroup = true;
    }
    return true;
  });
  return single && (holdsHas || holdsGroup) ? { group, has: holdsHas } : null;
}

/** One selector of a list, with a leading `:is(group:has(x) *)` or Tailwind
 *  `:is(:where(.group...)<state> *)` moved in front as `<group> `; any other
 *  selector comes back as it was. */
function rewriteSelector(selector) {
  if (!selector.includes(":is(") || (!selector.includes(":has(") && !selector.includes(":where(.group"))) {
    return selector;
  }
  const text = selector.trim();
  let compoundEnd = text.length;
  const hasMoves = [];
  const groupMoves = [];
  eachTopLevel(text, (i) => {
    if (COMBINATOR.test(text[i])) { compoundEnd = i; return false; }
    if (text.startsWith(":is(", i)) {
      const close = skipGroup(text, i + 3);
      const match = groupOfDescendants(text.slice(i + 4, close - 1));
      if (match) {
        const entry = { start: i, end: close, group: match.group };
        if (match.has) hasMoves.push(entry);
        else groupMoves.push(entry);
      }
    }
    return true;
  });
  const moves = hasMoves.length > 0 ? hasMoves : groupMoves;
  if (moves.length !== 1) return selector;
  const [{ start, end, group }] = moves;
  const own = text.slice(0, start) + text.slice(end, compoundEnd);
  if (!hasMoves.length && !own) return selector;
  return `${group} ${own || "*"}${text.slice(compoundEnd)}`;
}

/** Elements a conversation's rows are drawn in, from the document down. */
const AROUND_TRANSCRIPT = new RegExp(
  "(?:^|[^-\\w\\\\])(?::root|html|body)(?![-\\w])"
  + "|#(?:chatView|chatArea|chatMessages|messages-mount)(?![-\\w])"
  + "|\\.(?:app|center-col|center-body|center-pane-chat|main|peer-session-pane|chat-area|chat-messages"
  + "|phone-app|page|phone-conversation|phone-conversation-body)(?![-\\w])",
);

/** `text` cut at each character `test` accepts outside brackets. */
function splitTopLevel(text, test) {
  const parts = [];
  let start = 0;
  eachTopLevel(text, (i) => {
    if (!test(text[i])) return true;
    parts.push(text.slice(start, i));
    start = i + 1;
    return true;
  });
  parts.push(text.slice(start));
  return parts.map((part) => part.trim()).filter(Boolean);
}
const compoundsOf = (selector) => splitTopLevel(selector, (c) => COMBINATOR.test(c));

/** The functional pseudo-classes of a compound: name and argument. */
function functionsOf(compound) {
  const found = [];
  eachTopLevel(compound, (i) => {
    const name = /^:([-a-z]+)\($/.exec(compound.slice(compound.lastIndexOf(":", i), i + 1));
    if (compound[i] === "(" && name) found.push({ name: name[1], argument: compound.slice(i + 1, skipGroup(compound, i) - 1), start: i - name[1].length - 1, end: skipGroup(compound, i) });
    return true;
  });
  return found;
}

/** The compound without what it only asks about: `:has()`, `:not()` and
 *  attribute tests. */
function ownNames(compound) {
  let text = compound;
  for (const { name, start, end } of functionsOf(compound).reverse()) {
    if (name === "has" || name === "not") text = text.slice(0, start) + text.slice(end);
  }
  return text;
}
const withoutAttributes = (text) => {
  let out = "";
  eachTopLevel(text, (i) => { if (text[i] !== "[") out += text[i]; return true; });
  return out;
};
/** Functions that stand for what they hold; the last two are CSS modules'. */
const ALIASES = new Set(["is", "where", "global", "local"]);
const NAMED = /(?:^|[^\\])[.#]/;
/** What a compound asks of its element itself, and its functions apart. */
function partsOf(compound) {
  const own = ownNames(compound);
  const functions = functionsOf(own);
  let outside = own;
  for (const { start, end } of [...functions].reverse()) outside = outside.slice(0, start) + outside.slice(end);
  return { outside, functions };
}
/** Named by a class or an id, in every branch of an `:is()` / `:where()`. */
function isNamed(compound) {
  const { outside, functions } = partsOf(compound);
  if (NAMED.test(withoutAttributes(outside))) return true;
  return functions.some(({ name, argument }) => ALIASES.has(name)
    && splitTopLevel(argument, (c) => c === ",").every((branch) => isNamed(compoundsOf(branch).at(-1) ?? "")));
}

/** Every `:has()` of a compound, also within its `:is()`, `:where()` and
 *  `:not()`; `nested` when it sits in one that goes on to another element. */
function hasIn(compound, nested = false) {
  return functionsOf(compound).flatMap(({ name, argument }) => {
    if (name === "has") return [{ argument, nested }];
    if (!argument.includes(":has(")) return [];
    return splitTopLevel(argument, (c) => c === ",").flatMap((branch) => {
      const parts = compoundsOf(branch);
      return parts.flatMap((part) => hasIn(part, nested || parts.length > 1));
    });
  });
}

/** The compound is one of the elements around the transcript: by its own
 *  name, or, nameless itself, by what its `:is()` / `:where()` accept.
 *  `.x:where(:root *)` is some element of its own, under the root. */
function aroundTranscript(compound) {
  const { outside, functions } = partsOf(compound);
  if (AROUND_TRANSCRIPT.test(outside)) return true;
  return !NAMED.test(withoutAttributes(outside)) && functions.some(({ name, argument }) => ALIASES.has(name)
    && splitTopLevel(argument, (c) => c === ",").some((branch) => aroundTranscript(compoundsOf(branch).at(-1) ?? "")));
}

/** Why a selector's `:has()` restyles rows that have nothing to do with it;
 *  null when it does not. */
function costlyHas(selector) {
  if (!selector.includes(":has(")) return null;
  const compounds = compoundsOf(selector);
  for (const [index, compound] of compounds.entries()) {
    const found = hasIn(compound);
    if (!found.length) continue;
    if (found.some(({ nested }) => nested)) return "its :has() sits in an :is(), :where() or :not() that goes on to another element";
    const branches = found.flatMap(({ argument }) => splitTopLevel(argument, (c) => c === ","));
    if (branches.some((branch) => compoundsOf(branch).at(-1) === "*")) return "its :has() looks for `*`, so every insertion asks it again";
    if (/^\*?$/.test(ownNames(compound).trim())) return "its :has() is asked of every element of the page";
    if (index < compounds.length - 1 && !isNamed(compounds.at(-1))) return "what it styles is named by no class or id";
    if (aroundTranscript(compound)
      && branches.some((branch) => !/^[>+~]/.test(branch) || compoundsOf(branch).length > 1)) {
      return "its :has() looks through everything in an element around the transcript";
    }
  }
  return null;
}

/** A rule's selectors with each `&` filled in from the rules around it:
 *  Tailwind nests its variants in a development build. */
function fullSelectors(rule) {
  let parent = rule.parent;
  while (parent && parent.type !== "rule") parent = parent.parent;
  if (!parent) return rule.selectors;
  return fullSelectors(parent).flatMap((outer) => rule.selectors.map((inner) =>
    inner.includes("&") ? inner.replaceAll("&", () => outer) : `${outer} ${inner}`));
}

module.exports = () => ({
  postcssPlugin: "openprogram-has-ancestor",
  // After Tailwind's own `Once` has written the utilities.
  OnceExit(root) {
    root.walkRules((rule) => {
      if (!rule.selector.includes(":is(")) return;
      const selectors = rule.selectors;
      const rewritten = selectors.map(rewriteSelector);
      if (rewritten.some((selector, i) => selector !== selectors[i])) rule.selectors = rewritten;
    });
    root.walkRules((rule) => {
      // A library's sheet is its own; its rules are not ours to rename.
      if (/[\\/]node_modules[\\/]/.test(rule.source?.input.file ?? "")) return;
      if (!rule.some((node) => node.type === "decl")) return;
      for (const selector of fullSelectors(rule)) {
        const reason = costlyHas(selector);
        if (!reason) continue;
        throw rule.error(
          `\`${selector}\` restyles the conversation on every change: ${reason}. `
          + "Mark the state with an attribute on the element the rule starts from "
          + "(docs/reference/design/ui/performance-architecture.html, \"No :has() over everything\").",
          { plugin: "openprogram-has-ancestor" },
        );
      }
    });
  },
});
module.exports.postcss = true;
module.exports.rewriteSelector = rewriteSelector;
module.exports.costlyHas = costlyHas;
