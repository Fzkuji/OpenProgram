/**
 * A rect or size read inside `useLayoutEffect` runs during the commit,
 * after React wrote the DOM, so the browser lays the page out once for the
 * read and again for the paint. Use the sizes a ResizeObserver reports, or
 * read in a frame callback. A read that must happen before the first paint
 * says why with a `// layout-read: <reason>` comment anywhere from the line
 * above the `useLayoutEffect` call down to the read.
 */
import { hasReasonComment } from "./shared.mjs";

const READ_METHODS = new Set(["getBoundingClientRect", "getClientRects"]);
const READ_PROPERTIES = new Set([
  "offsetWidth", "offsetHeight", "clientWidth", "clientHeight", "scrollWidth", "scrollHeight",
]);

function isLayoutEffect(node) {
  if (node?.type !== "CallExpression") return false;
  const callee = node.callee;
  if (callee.type === "Identifier") return callee.name === "useLayoutEffect";
  return callee.type === "MemberExpression" && !callee.computed
    && callee.property.type === "Identifier" && callee.property.name === "useLayoutEffect";
}

/** The `useLayoutEffect(...)` call whose callback holds `node`, if any. */
function enclosingLayoutEffect(node) {
  for (let current = node; current.parent; current = current.parent) {
    const parent = current.parent;
    if (isLayoutEffect(parent) && parent.arguments[0] === current) return parent;
  }
  return null;
}

export default {
  meta: {
    type: "problem",
    docs: { description: "No rect or size reads inside useLayoutEffect without a reason" },
    schema: [],
    messages: {
      read: "{{name}} inside useLayoutEffect lays the page out twice per commit. Use the size a "
        + "ResizeObserver reports or read in requestAnimationFrame; if it must run before paint, "
        + "add `// layout-read: <reason>`.",
    },
  },
  create(context) {
    function check(node, name) {
      const effect = enclosingLayoutEffect(node);
      if (!effect) return;
      if (hasReasonComment(context.sourceCode, node, "layout-read", effect.loc.start.line)) return;
      context.report({ node, messageId: "read", data: { name } });
    }
    return {
      CallExpression(node) {
        const callee = node.callee;
        if (callee.type === "Identifier" && callee.name === "getComputedStyle") {
          check(node, "getComputedStyle()");
        } else if (callee.type === "MemberExpression" && !callee.computed && callee.property.type === "Identifier") {
          const name = callee.property.name;
          if (READ_METHODS.has(name) || name === "getComputedStyle") check(node, `${name}()`);
        }
      },
      MemberExpression(node) {
        if (node.computed || node.property.type !== "Identifier" || !READ_PROPERTIES.has(node.property.name)) return;
        const parent = node.parent;
        if (parent.type === "AssignmentExpression" && parent.left === node) return;
        check(node, node.property.name);
      },
    };
  },
};
